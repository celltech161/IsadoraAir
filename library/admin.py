import json

from adminsortable2.admin import SortableAdminBase, SortableAdminMixin, SortableTabularInline
from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from library.auth_forms import InviteCapablePasswordResetForm
from django.contrib.auth.forms import UserChangeForm as DjangoUserChangeForm
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Count
from django.http import HttpResponseRedirect
from django.template.loader import render_to_string
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import escape, format_html, format_html_join
from django.utils.safestring import mark_safe

from authz.admin import TalentAssignmentInline
from hardware.signals import _write_engine_command
from isadoraair import env_admin, env_config
from library.services import fade_to_stop_policy, rotation_policy
from monitoring.services.config_audit import emit_config_change_event

from .models import (
    Album,
    AnalysisConfig,
    Artist,
    RecencyConfig,
    Category,
    CategoryKind,
    EmailLog,
    GroupAccess,
    Holiday,
    HourRefillInstall,
    HourRefillPolicy,
    LogFillConfig,
    LogItem,
    MediaAdmissionConfig,
    MediaPlaybackIncident,
    MediaRemediation,
    MediaReview,
    NavMenuItem,
    PlayEvent,
    PlayEventSegment,
    Playlist,
    PlaylistItem,
    PlaylistLog,
    PlayoutTransportConfig,
    RemoteDJConfig,
    Rotation,
    RotationPolicy,
    RotationPolicyCategory,
    RotationSlot,
    RoyaltyReport,
    ScheduleBlock,
    ScheduleProfile,
    ScheduleProfileState,
    Genre,
    FXBusConfig,
    FXCart,
    StationInfo,
    VoiceTrack,
    VoiceTrackConfig,
    StationTimeConfig,
    TuneInConfig,
    Track,
    UITheme,
    CDRipConfig,
    UploadConfig,
)


# The `library` app has accumulated models that aren't really "song library"
# related (scheduling/traffic, site-wide config). Rather than a real Django
# app split (would mean renaming app_labels and migrating tables), this
# just regroups the admin index/sidebar display into clearer sections.
# Every model keeps living in `library` underneath — only the admin UI
# grouping changes.
_TRAFFIC_MODELS = {"playlist", "rotation", "scheduleblock", "playlistlog"}
_CONFIG_MODELS = {"analysisconfig", "mediaadmissionconfig", "recencyconfig", "rotationpolicy", "uitheme", "logfillconfig", "hourrefillpolicy", "uploadconfig", "navmenuitem", "remotedjconfig", "stationtimeconfig", "stationinfo", "tuneinconfig", "fxbusconfig", "fxcart", "voicetrackconfig", "playouttransportconfig"}
_LOG_MODELS = {"emaillog", "playevent", "playeventsegment", "mediaplaybackincident", "royaltyreport"}


_REMOTE_DJ_CONFIG_AUDIT_FIELDS = (
    "enabled", "stun_server", "ice_udp_min_port", "ice_udp_max_port",
    "reconnect_grace_seconds", "auto_reconnect_enabled",
)
_REMOTE_DJ_APPLY_MODES = {
    "enabled": "engine_restart_required",
    "stun_server": "next_remote_dj_session",
    "ice_udp_min_port": "next_remote_dj_session",
    "ice_udp_max_port": "next_remote_dj_session",
    "reconnect_grace_seconds": "next_remote_dj_recovery_decision",
    # Roadmap 2.17 Package B: read fresh by /api/remote-dj/reconnect-policy/,
    # which a browser must consult before EVERY automatic reconnect attempt.
    "auto_reconnect_enabled": "next_remote_dj_reconnect_decision",
}
_FX_BUS_CONFIG_AUDIT_FIELDS = ("volume_db", "polyphony_cap")
_FX_BUS_APPLY_MODES = {
    # Admin publishes reload_fx_config only after the save commits. The
    # audit remains persistence evidence, not proof the engine consumed it.
    "volume_db": "live_runtime_update_after_commit",
    # _fx_fire() reads this value fresh before admitting each new fire.
    "polyphony_cap": "next_fx_fire",
}
_PLAYOUT_TRANSPORT_CONFIG_AUDIT_FIELDS = (
    "start_next_fade_ms", "start_next_releases_manual",
    "fade_stop_silence_enabled", "fade_stop_silence_timeout_s", "fade_stop_silence_threshold_dbfs",
)
_PLAYOUT_TRANSPORT_APPLY_MODES = {
    # api_engine_start_next reads the saved row per click and carries the
    # values in that command; a running transition keeps its own values.
    "start_next_fade_ms": "next_start_next_command",
    "start_next_releases_manual": "next_start_next_command",
    "fade_stop_silence_enabled": "next_fade_to_stop_command",
    "fade_stop_silence_timeout_s": "next_fade_to_stop_command",
    "fade_stop_silence_threshold_dbfs": "next_fade_to_stop_command",
}
_VOICE_TRACK_CONFIG_AUDIT_FIELDS = (
    "program_duck_db", "duck_ramp_ms", "min_gap_ms",
)
_VOICE_TRACK_APPLY_MODES = {
    "program_duck_db": "next_voice_track_sequence",
    "duck_ramp_ms": "next_voice_track_phase",
    "min_gap_ms": "next_voice_track_gap",
}


def _persisted_singleton_config_snapshot(model, obj, fields):
    """Read only the explicit pre-save configuration allowlist."""

    if not getattr(obj, "pk", None):
        return None
    row = model.objects.filter(pk=obj.pk).values("pk", *fields).first()
    if row is None:
        return None
    return {
        "pk": row["pk"],
        "values": {field: row[field] for field in fields},
    }


def _current_singleton_config_snapshot(obj, fields):
    return {
        "pk": obj.pk,
        "values": {field: getattr(obj, field) for field in fields},
    }


def _audit_library_singleton_config_change(
    *, request, action, before, after, fields, title, object_type, object_name,
    apply_modes, redacted_fields=(), restart_fields=(),
):
    """Queue one sanitized, commit-safe event for an explicit allowlist."""

    old_values = (before or {}).get("values", {})
    new_values = after["values"]
    changed_fields = (
        list(fields)
        if before is None
        else [field for field in fields if old_values[field] != new_values[field]]
    )
    if not changed_fields:
        return

    redacted = frozenset(redacted_fields)
    changes = {
        field: {
            "old": old_values.get(field) if before is not None else None,
            "new": new_values[field],
        }
        for field in changed_fields
        if field not in redacted
    }
    changed_redacted_fields = [
        field for field in changed_fields if field in redacted
    ]
    restart_changed = set(restart_fields).intersection(changed_fields)

    # Explicit creation is only possible when no singleton exists. A disabled
    # Remote DJ creation does not alter engine topology; an enabled one does.
    restart_required = bool(restart_changed)
    if action == "create" and "enabled" in restart_changed:
        restart_required = bool(new_values["enabled"])
    resolved_apply_modes = {
        field: apply_modes[field] for field in changed_fields
    }
    if (
        action == "create"
        and "enabled" in resolved_apply_modes
        and not new_values["enabled"]
    ):
        resolved_apply_modes["enabled"] = "saved_disabled_state_no_runtime_change"

    emit_config_change_event(
        category="library",
        title=title,
        action=action,
        object_type=object_type,
        object_id=after["pk"],
        object_name=object_name,
        changed_fields=changed_fields,
        changes=changes,
        redacted_fields=changed_redacted_fields,
        request=request,
        apply_modes=resolved_apply_modes,
        restart_required=restart_required,
    )


class SectionedAdminSite(admin.AdminSite):
    def get_app_list(self, request, app_label=None):
        app_dict = self._build_app_dict(request, app_label)
        if aircheck_app := app_dict.get("aircheck"):
            for entry in aircheck_app["models"]:
                entry["name"] = str(self._registry[entry["model"]].opts.verbose_name_plural)
        library_app = app_dict.pop("library", None)
        if library_app:
            traffic_app = {**library_app, "name": "Traffic", "models": []}
            config_app = {**library_app, "name": "Config", "models": []}
            logs_app = {**library_app, "name": "Logs", "models": []}
            plain_models = []
            for model in library_app["models"]:
                key = model["object_name"].lower()
                if key in _TRAFFIC_MODELS:
                    traffic_app["models"].append(model)
                elif key in _CONFIG_MODELS:
                    config_app["models"].append(model)
                elif key in _LOG_MODELS:
                    logs_app["models"].append(model)
                else:
                    plain_models.append(model)
            library_app["models"] = plain_models

            app_dict["library"] = library_app
            if traffic_app["models"]:
                app_dict["library_traffic"] = traffic_app
            if config_app["models"]:
                app_dict["library_config"] = config_app
            if logs_app["models"]:
                app_dict["library_logs"] = logs_app

        app_list = sorted(app_dict.values(), key=lambda x: x["name"].lower())
        for app in app_list:
            app["models"].sort(key=lambda x: x["name"])
        return app_list


admin.site.__class__ = SectionedAdminSite


@admin.register(Artist)
class ArtistAdmin(admin.ModelAdmin):
    list_display = ["name", "created_at"]
    search_fields = ["name"]
    fields = ["name", "cover_art"]


@admin.register(Album)
class AlbumAdmin(admin.ModelAdmin):
    list_display = ["title", "album_artist", "year"]
    search_fields = ["title", "album_artist"]
    list_filter = ["year"]
    fields = ["title", "album_artist", "year", "cover_art"]


@admin.register(Genre)
class GenreAdmin(admin.ModelAdmin):
    list_display = ["name"]
    search_fields = ["name"]


class RGBAColorWidget(forms.TextInput):
    """A native color picker (hue/sat/lightness) plus a separate opacity
    slider, combined client-side into the rgba() string this field
    actually stores. No JS library/CDN dependency — this box is LAN-only
    with no guaranteed internet access, so everything here is stock
    browser widgets + vanilla JS."""

    _TEMPLATE = """
<input type="hidden" name="__NAME__" id="__ID__" value="__VALUE__">
<input type="color" id="__ID___color" style="vertical-align:middle;">
<input type="range" id="__ID___alpha" min="0" max="100" step="1" style="vertical-align:middle; width:110px; margin-left:6px;">
<span id="__ID___alpha_label" style="display:inline-block; width:2.5em; font-size:0.85em;"></span>
<span id="__ID___preview" style="display:inline-block; width:22px; height:22px; border:1px solid #999; vertical-align:middle; margin-left:4px;"></span>
<script>
(function () {
    // Reads exactly what library.models.validate_css_color accepts: #rgb, #rgba,
    // #rrggbb, #rrggbbaa, rgb()/rgba(). Anything else returns null and is left alone.
    function parseColor(v) {
        v = (v || '').trim();
        var m = v.match(/^rgba?\\(\\s*(\\d+)\\s*,\\s*(\\d+)\\s*,\\s*(\\d+)\\s*(?:,\\s*([\\d.]+))?\\s*\\)$/i);
        if (m) return {r: +m[1], g: +m[2], b: +m[3], a: m[4] !== undefined ? parseFloat(m[4]) : 1};
        m = v.match(/^#([0-9a-f])([0-9a-f])([0-9a-f])([0-9a-f])?$/i);
        if (m) return {r: parseInt(m[1] + m[1], 16), g: parseInt(m[2] + m[2], 16), b: parseInt(m[3] + m[3], 16),
                       a: m[4] !== undefined ? parseInt(m[4] + m[4], 16) / 255 : 1};
        m = v.match(/^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})?$/i);
        if (m) return {r: parseInt(m[1], 16), g: parseInt(m[2], 16), b: parseInt(m[3], 16),
                       a: m[4] !== undefined ? parseInt(m[4], 16) / 255 : 1};
        return null;
    }
    function toHex(n) { return Math.max(0, Math.min(255, n)).toString(16).padStart(2, '0'); }

    var hidden = document.getElementById('__ID__');
    var colorInput = document.getElementById('__ID___color');
    var alphaInput = document.getElementById('__ID___alpha');
    var alphaLabel = document.getElementById('__ID___alpha_label');
    var preview = document.getElementById('__ID___preview');

    // Initialise the CONTROLS from the stored value, but never rewrite the stored
    // value itself: opening a form must not change a colour. An unreadable value
    // shows the neutral fallback in the controls and stays exactly as stored.
    var initial = parseColor(hidden.value) || {r: 55, g: 65, b: 81, a: 1};
    colorInput.value = '#' + toHex(initial.r) + toHex(initial.g) + toHex(initial.b);
    alphaInput.value = Math.round(initial.a * 100);
    alphaLabel.textContent = alphaInput.value + '%';
    preview.style.background = hidden.value || ('rgba(' + initial.r + ', ' + initial.g + ', ' + initial.b + ', ' + initial.a + ')');

    // Only an actual change to the picker or the opacity slider recomputes it.
    function update() {
        var hex = colorInput.value;
        var r = parseInt(hex.substr(1, 2), 16);
        var g = parseInt(hex.substr(3, 2), 16);
        var b = parseInt(hex.substr(5, 2), 16);
        var a = alphaInput.value / 100;
        var rgba = 'rgba(' + r + ', ' + g + ', ' + b + ', ' + a.toFixed(2) + ')';
        hidden.value = rgba;
        preview.style.background = rgba;
        alphaLabel.textContent = alphaInput.value + '%';
    }
    colorInput.addEventListener('input', update);
    alphaInput.addEventListener('input', update);
})();
</script>
"""

    def render(self, name, value, attrs=None, renderer=None):
        widget_id = (attrs or {}).get("id", f"id_{name}")
        html = self._TEMPLATE
        html = html.replace("__NAME__", escape(name))
        html = html.replace("__ID__", escape(widget_id))
        html = html.replace("__VALUE__", escape(value or ""))
        return mark_safe(html)


class OpacitySliderWidget(forms.Widget):
    """A 0-100% slider for a 0.0-1.0 opacity/fraction field, in the same
    vanilla-JS, no-dependency style as RGBAColorWidget's opacity slider.

    The hidden input carries the real stored value (0.0-1.0) and is rewritten
    ONLY when the slider is moved, so an existing value such as 0.333 survives
    a save that never touched the slider. The slider and label show the whole
    percentage. ``low_label``/``high_label`` say what the two ends mean."""

    _TEMPLATE = """
<input type="hidden" name="__NAME__" id="__ID__" value="__VALUE__">
<input type="range" id="__ID___slider" min="0" max="100" step="1" style="vertical-align:middle; width:220px;" aria-label="__LABEL__">
<span id="__ID___pct" style="display:inline-block; width:3em; font-size:0.85em; margin-left:6px;"></span>
<span style="font-size:0.8em; color:#666;">0% = __LOW__ &middot; 100% = __HIGH__</span>
<script>
(function () {
    var hidden = document.getElementById('__ID__');
    var slider = document.getElementById('__ID___slider');
    var label = document.getElementById('__ID___pct');
    var v = parseFloat(hidden.value);
    if (isNaN(v)) { v = 0; }
    slider.value = Math.max(0, Math.min(100, Math.round(v * 100)));
    label.textContent = slider.value + '%';
    slider.addEventListener('input', function () {
        hidden.value = (slider.value / 100).toFixed(2);
        label.textContent = slider.value + '%';
    });
})();
</script>
"""

    def __init__(self, attrs=None, *, low_label="invisible", high_label="fully opaque", aria_label="Opacity"):
        super().__init__(attrs)
        self.low_label, self.high_label, self.aria_label = low_label, high_label, aria_label

    def render(self, name, value, attrs=None, renderer=None):
        widget_id = (attrs or {}).get("id", f"id_{name}")
        html = self._TEMPLATE
        for token, text in (
            ("__NAME__", name), ("__ID__", widget_id),
            ("__VALUE__", "" if value is None else str(value)),
            ("__LABEL__", self.aria_label), ("__LOW__", self.low_label), ("__HIGH__", self.high_label),
        ):
            html = html.replace(token, escape(text))
        return mark_safe(html)


@admin.register(CategoryKind)
class CategoryKindAdmin(admin.ModelAdmin):
    list_display = ["name", "code", "fill_color", "sort_order", "send_to_tunein_air"]
    list_editable = ["fill_color", "sort_order", "send_to_tunein_air"]
    ordering = ["sort_order", "name"]

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        # Covers both the regular add/change form and the changelist's
        # list_editable formset — both route through this hook, unlike
        # `ModelAdmin.form`, which only affects the former.
        if db_field.name == "fill_color":
            kwargs["widget"] = RGBAColorWidget
        return super().formfield_for_dbfield(db_field, request, **kwargs)


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ["code", "name", "kind", "track_count", "recency_mode", "artist_separation", "title_separation", "sort_order"]
    list_editable = ["name", "kind", "sort_order"]
    list_filter = ["kind", "recency_mode"]
    search_fields = ["code", "name"]
    fieldsets = [
        (None, {"fields": ["code", "name", "kind", "description", "color", "sort_order"]}),
        ("Recency Overrides", {
            "fields": ["recency_mode", "artist_separation", "title_separation"],
            "description": "Leave separation fields blank to use global defaults from Recency Configuration.",
        }),
        ("Cue-point Analysis Overrides", {
            "fields": ["next_start_threshold_db_override", "cue_in_threshold_db_override",
                       "cue_out_mode_override", "cue_out_threshold_db_override"],
            "description": (
                "Per-category dBFS thresholds for the automatic cue-point "
                "analyzer (analyze_tracks). Leave blank to use the global "
                "defaults from Analysis Configuration. Use MORE-NEGATIVE "
                "values (quieter, e.g. -35 dBFS instead of the default -26) "
                "for genres that sit below normal broadcast level -- "
                "classical, ambient, spoken word -- otherwise the "
                "next-track trigger fires over the natural tail. Category "
                "detail page in the frontend has a \"Re-analyze Tracks\" "
                "button that re-runs the analysis on every track in the "
                "category with these overrides applied."
            ),
        }),
        ("RBDS Overrides", {
            "fields": ["rbds_pty_override", "rbds_ptyn"],
            "description": (
                "Overrides the station-wide RBDS PTY (see "
                "/admin/rbds/rbdsconfig/1/change/) while a track from this "
                "category is playing. PTYN is a free-text label sent "
                "alongside PTY, e.g. PTY=Rock with PTYN='CLASSIC'."
            ),
        }),
    ]

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_track_count=Count("tracks"))

    @admin.display(description="Tracks", ordering="_track_count")
    def track_count(self, obj):
        return obj._track_count


@admin.register(Holiday)
class HolidayAdmin(admin.ModelAdmin):
    list_display = ["code", "name", "month", "day", "ramp_in_days", "ramp_out_days"]


@admin.action(description="Mark selected tracks as ready to air")
def mark_ready2air(modeladmin, request, queryset):
    from library.services import media_review
    with transaction.atomic():
        rows = Track.objects.select_for_update().filter(pk__in=list(queryset.values_list("pk", flat=True)))
        ids = set(rows.filter(ready2air=False).values_list("pk", flat=True))
        refused = {pk: why for pk in sorted(ids) if (why := media_review.approval_refusal(pk))}
        Track.objects.filter(pk__in=ids - refused.keys()).update(ready2air=True)
    for why in dict.fromkeys(refused.values()):
        skipped = [f"#{pk}" for pk, reason in refused.items() if reason == why]
        messages.warning(request, f"{len(skipped)} Track(s) not marked: {', '.join(skipped[:20])}"
                                  f"{' and more' if len(skipped) > 20 else ''}. {why}")
    for text in media_review.approval_warnings(ids - refused.keys()):
        messages.warning(request, text)

@admin.action(description="Mark selected tracks as NOT ready to air")
def mark_not_ready2air(modeladmin, request, queryset):
    queryset.update(ready2air=False)

class BlockedSlotsWidget(forms.Widget):
    """Renders the same 7x24 grid partial used on the public track detail
    page (library/_blocked_slots_grid.html) inline in the admin change
    form. Each cell saves itself immediately via its own AJAX toggle
    endpoint (api_track_blocked_slot_toggle) -- it is NOT part of the
    surrounding form's normal POST data at all (no <input name=...> is
    ever rendered), so value_from_datadict() below always re-reads the
    live DB value rather than trusting the submitted form data. Without
    that, clicking the main admin "Save" button for any unrelated reason
    (e.g. fixing a typo in the title) would silently wipe out every
    previously-toggled slot back to Django's default empty-list value."""

    def __init__(self, track_id=None, *args, **kwargs):
        self.track_id = track_id
        super().__init__(*args, **kwargs)

    def render(self, name, value, attrs=None, renderer=None):
        if not self.track_id:
            return mark_safe("<p>(save the track first)</p>")
        # SimpleArrayField's own prepare_value() pre-stringifies the list
        # into a comma-joined string (e.g. "10,50") before it ever reaches
        # this widget, since that's what its default text-input widget
        # expects -- confirmed live (the admin path produced a broken
        # `new Set(10,50)` in the rendered JS before this normalization,
        # while the plain track_detail.html include path, which passes
        # the real Python list directly, never hit this).
        if isinstance(value, str):
            blocked_slots = [int(v) for v in value.split(",") if v.strip()]
        else:
            blocked_slots = list(value or [])
        return mark_safe(render_to_string("library/_blocked_slots_grid.html", {
            "track_id": self.track_id,
            "blocked_slots": blocked_slots,
        }))

    def value_from_datadict(self, data, files, name):
        if not self.track_id:
            return []
        return Track.objects.filter(pk=self.track_id).values_list(
            "blocked_slots", flat=True
        ).first() or []


class TrackAdminForm(forms.ModelForm):
    class Meta:
        model = Track
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["blocked_slots"].widget = BlockedSlotsWidget(track_id=self.instance.pk)


@admin.register(Track)
class TrackAdmin(admin.ModelAdmin):
    form = TrackAdminForm
    list_display = ["title", "artist", "album", "category", "duration_seconds", "isrc", "ready2air"]
    list_filter = ["ready2air", "category", "additional_categories", "energy", "end_type", "format"]
    search_fields = ["title", "artist__name", "album__title", "isrc"]
    list_editable = ["ready2air", "category"]
    list_per_page = 50
    list_select_related = ["artist", "album", "category"]
    raw_id_fields = ["artist", "album", "genre"]
    # 108 categories -- the dual-list-with-search widget is far more usable
    # here than Django's plain multi-select for a field with this many options.
    filter_horizontal = ["additional_categories"]
    actions = [mark_ready2air, mark_not_ready2air]
    # Cue points are shown, never edited, here: they change only through the cue-marker
    # authority (Track Detail, which checks the marker revision), so this form can neither
    # bypass marker protection nor overwrite newer cue points from a stale admin page.
    readonly_fields = ["audio_preview", "cue_in_seconds", "cue_out_seconds", "next_start_seconds",
                       "intro_until_seconds", "sweep_start_seconds", "outro_starts_seconds",
                       "hook_in_seconds", "hook_out_seconds", "cue_marker_state", "cue_marker_revision",
                       "analysis_requested_at"]

    @admin.display(description="Preview")
    def audio_preview(self, obj):
        # Plays through the browser's own output device, not the studio
        # monitor -- just a quick listen while reviewing, not a
        # broadcast-chain feature. Native browser codec support varies
        # (aiff/mp2 may not play in every browser even though the file is
        # served correctly) -- not fixable without on-the-fly transcoding.
        if not obj.pk or not obj.filepath:
            return "(save first)"
        url = reverse("library:api-track-audio", args=[obj.pk])
        return format_html('<audio controls preload="none" src="{}"></audio>', url)

    def save_model(self, request, obj, form, change):
        # Also the list's own checkboxes. A hold stays until it is released in Media review. This form can also give a Track
        # its file, so the Track is saved first and Ready to Air is decided for the file it has then, in one transaction.
        from library.services import media_review
        with transaction.atomic():
            stored = Track.objects.select_for_update().filter(pk=obj.pk).values("ready2air", "filepath").first()
            new_file = stored is None or stored["filepath"] != obj.filepath
            if not obj.ready2air or stored and stored["ready2air"] and not new_file:
                super().save_model(request, obj, form, change)       # nothing is approved; an earlier approval stays
                return
            obj.ready2air = False
            super().save_model(request, obj, form, change)
            refusal = media_review.approval_refusal(
                obj.pk, new_source=new_file, approved=bool(stored and stored["ready2air"]))
            if refusal:
                messages.warning(request, f"“{obj}” is not Ready to Air. {refusal}")
                return
            obj.ready2air = True
            obj.save(update_fields=["ready2air", "updated_at"])
            warnings = media_review.approval_warnings([obj.pk])
            if new_file:
                warnings = [f"The analysis has not finished for the file of “{obj}”. It is Ready to Air all the same."]
            for text in warnings:
                messages.warning(request, text)

    def get_deleted_objects(self, objs, request):
        from library.services import guarded_deletion

        # The review history is read-only in Admin, and goes with its Track all the same.
        to_delete, counts, perms_needed, protected = super().get_deleted_objects(objs, request)
        # What uses a Track keeps it from being deleted here as in the Library. Django then offers no confirmation.
        tracks = list(objs[:guarded_deletion.SELECTION_MAX + 1])
        if len(tracks) > guarded_deletion.SELECTION_MAX:
            protected = [*protected, f"Delete at most {guarded_deletion.SELECTION_MAX} Tracks at a time."]
        else:
            check = guarded_deletion.operator_check()
            protected = [*protected, *(f"{track}: {'; '.join(reasons)}" for track in tracks if (reasons := check(track)))]
        return to_delete, counts, set(perms_needed) - {MediaReview._meta.verbose_name}, protected

    def delete_view(self, request, object_id, extra_context=None):
        try:
            return super().delete_view(request, object_id, extra_context)
        except _TrackInUse as exc:                       # undone as a whole, with the entry in Admin's history
            messages.error(request, str(exc))
            return HttpResponseRedirect(reverse("admin:library_track_change", args=[object_id]))

    @staticmethod
    def _delete(request, track, said):
        """``said``: gets every result, once the transaction around this has committed."""
        from library.services import guarded_deletion

        cleanup, reasons = guarded_deletion.delete(track.pk, check=guarded_deletion.operator_check(), user=request.user,
                                                   on_done=said)
        if cleanup is None:
            raise _TrackInUse(f"“{track}” was not deleted: {'; '.join(reasons)}.")

    def delete_model(self, request, obj):
        # Single-object delete (after Django's own confirmation page).
        def said(cleanup):
            if cleanup.outcome != "deleted":
                messages.warning(request, f"“{obj}”: {cleanup.message}")
        self._delete(request, obj, said)

    def delete_queryset(self, request, queryset):
        # Bulk "Delete selected" action, after Django's own confirmation page, which shows no button if anything blocks one.
        lines = []
        for track in list(queryset):
            def said(cleanup, track=track):
                if cleanup.outcome != "deleted":
                    lines.append((messages.WARNING, f"“{track}”: {cleanup.message}"))
            try:
                self._delete(request, track, said)
            except _TrackInUse as exc:
                lines.append((messages.ERROR, str(exc)))
        def tell():
            for level, text in lines[:20]:
                messages.add_message(request, level, text)
            if len(lines) > 20:
                messages.warning(request, f"{len(lines) - 20} more like these. Library Reconciliation lists the files that are still there.")
        transaction.on_commit(tell)


class _TrackInUse(Exception):
    pass


@admin.register(MediaReview)
class MediaReviewAdmin(admin.ModelAdmin):
    """The permanent history of media review decisions. They are made in Library Reconciliation and Track Detail."""
    list_display = ["created_at", "track", "decision", "need", "reviewer_name", "reason", "current"]
    list_filter = ["decision", "current", "need"]
    search_fields = ["track__title", "reviewer_name", "reason"]
    list_select_related = ["track__artist"]
    date_hierarchy = "created_at"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(MediaAdmissionConfig)
class MediaAdmissionConfigAdmin(admin.ModelAdmin):
    AUDITED = ("approval", "deliveries", "keep_days", "keep_megabytes")
    fields = list(AUDITED)
    radio_fields = {"approval": admin.VERTICAL, "deliveries": admin.VERTICAL}

    def has_add_permission(self, request):
        return not MediaAdmissionConfig.objects.exists() and super().has_add_permission(request)

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        before = _persisted_singleton_config_snapshot(MediaAdmissionConfig, obj, self.AUDITED) if change else None
        super().save_model(request, obj, form, change)
        _audit_library_singleton_config_change(
            request=request, action="update" if change else "create", before=before,
            after=_current_singleton_config_snapshot(obj, self.AUDITED), fields=self.AUDITED,
            title="Media admission policy updated", object_type="library.MediaAdmissionConfig",
            object_name="Media Review and Admission", apply_modes={"approval": "next_approval", **dict.fromkeys(self.AUDITED[1:], "next_delivery")})


@admin.action(description="Delete the kept originals of the selected operations (only after their retention date)")
def delete_kept_originals(modeladmin, request, queryset):
    from library.services import media_remediation
    freed, count = 0, 0
    for pk in list(queryset.order_by("pk").values_list("pk", flat=True)):
        try:
            freed += media_remediation.delete_original(pk, user=request.user)
            count += 1
        except media_remediation.Refused as exc:
            messages.warning(request, f"Operation {pk}: {exc}")
        except OSError as exc:
            messages.error(request, f"Operation {pk}: the original could not be deleted ({type(exc).__name__}).")
    if count:
        messages.success(request, f"{count} original(s) deleted, {freed / 1e6:,.1f} MB freed.")


@admin.register(MediaRemediation)
class MediaRemediationAdmin(admin.ModelAdmin):
    """The record of repairs and replacements, and the originals they left. The operations themselves are run in Track Detail
    and Media review; here an original can be deleted once it has been kept long enough."""
    list_display = ["id", "created_at", "kind", "track_id", "track_label", "state", "requested_by_name", "approved_by_name",
                    "original", "retain_until"]
    list_filter = ["state", "kind"]
    search_fields = ["=track_id", "track_label", "original_name", "original_sha256"]
    actions = [delete_kept_originals]

    @admin.display(description="Original")
    def original(self, obj):
        if not obj.original_name:
            return "–"
        if obj.original_deleted_at:
            return f"deleted by {obj.original_deleted_by_name}"
        from library.services import media_remediation
        if not media_remediation.original_present(obj):
            return "missing or changed on the disk"
        return f"kept, {obj.original_size / 1e6:,.1f} MB"

    def changelist_view(self, request, extra_context=None):
        from library.services import media_remediation
        try:
            s = media_remediation.storage()
            title = (f"Media repairs and replacements: {s['originals']} original(s) kept, {s['original_bytes'] / 1e6:,.1f} MB "
                     f"({s['deletable']} past the retention date)"
                     f"{', ' + str(s['missing']) + ' missing or changed' if s['missing'] else ''}; {s['candidates']} in progress, "
                     f"{s['candidate_bytes'] / 1e6:,.1f} MB; {s['free_bytes'] / 1e9:,.1f} GB free")
        except OSError:
            title = "Media repairs and replacements"
        return super().changelist_view(request, {**(extra_context or {}), "title": title})

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        if not request.user.has_perm("library.change_mediaremediation"):
            actions.pop("delete_kept_originals", None)
        return actions

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return obj is None and super().has_change_permission(request)

    def has_delete_permission(self, request, obj=None):
        return False


class RotationSlotInline(SortableTabularInline):
    model = RotationSlot
    extra = 1
    fields = ["category", "track"]
    autocomplete_fields = ["category", "track"]


@admin.register(Rotation)
class RotationAdmin(SortableAdminBase, admin.ModelAdmin):
    list_display = ["name", "description", "slot_count"]
    search_fields = ["name"]
    inlines = [RotationSlotInline]

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_slot_count=Count("slots"))

    @admin.display(description="Slots", ordering="_slot_count")
    def slot_count(self, obj):
        return obj._slot_count


class PlaylistItemInline(SortableTabularInline):
    model = PlaylistItem
    extra = 1
    fields = ["track"]
    autocomplete_fields = ["track"]


@admin.register(Playlist)
class PlaylistAdmin(SortableAdminBase, admin.ModelAdmin):
    list_display = ["name", "description", "item_count"]
    search_fields = ["name"]
    inlines = [PlaylistItemInline]

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_item_count=Count("items"))

    @admin.display(description="Items", ordering="_item_count")
    def item_count(self, obj):
        return obj._item_count


@admin.register(ScheduleProfile)
class ScheduleProfileAdmin(admin.ModelAdmin):
    """Inspection/engineering surface only. Profile lifecycle (create,
    clone, activate, archive) belongs to the /schedule/ UI; the active and
    default profiles are shown but only changed through ScheduleProfileState,
    and deletion is disabled here (referenced profiles are PROTECTed anyway)."""
    list_display = ["name", "uuid", "role", "sort_order", "is_archived", "block_count", "created_at"]
    list_filter = ["is_archived"]
    search_fields = ["name", "uuid"]
    readonly_fields = ["uuid", "is_archived", "created_at", "updated_at"]

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_block_count=Count("schedule_blocks"))

    @admin.display(description="Blocks", ordering="_block_count")
    def block_count(self, obj):
        return obj._block_count

    @admin.display(description="Role")
    def role(self, obj):
        # Read-only lookup: an admin display must never recover or rewrite
        # the state row (ScheduleProfileState.load() may create it).
        state = ScheduleProfileState.objects.filter(pk=1).first()
        if state is None:
            return "state missing"
        roles = []
        if obj.pk == state.active_profile_id:
            roles.append("ACTIVE")
        if obj.pk == state.default_profile_id:
            roles.append("DEFAULT")
        return ", ".join(roles)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ScheduleProfileState)
class ScheduleProfileStateAdmin(admin.ModelAdmin):
    """Read-only view of the active/default pointers. Deliberately not
    editable here so activation cannot happen as an unaudited admin click."""
    list_display = ["__str__", "active_profile", "default_profile", "updated_at"]
    readonly_fields = ["active_profile", "default_profile", "updated_at"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ScheduleBlock)
class ScheduleBlockAdmin(admin.ModelAdmin):
    list_display = ["__str__", "profile", "rotation", "playlist", "start_time", "end_time"]
    list_filter = ["profile", "day_of_week", "rotation", "playlist"]
    autocomplete_fields = ["rotation", "playlist"]

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        # Read-only lookup; if the state row is missing the field is simply
        # left for the operator to choose explicitly.
        active_id = ScheduleProfileState.objects.filter(pk=1).values_list("active_profile_id", flat=True).first()
        if active_id is not None:
            initial.setdefault("profile", active_id)
        return initial


class LogItemInline(admin.TabularInline):
    model = LogItem
    extra = 0
    raw_id_fields = ["track"]
    readonly_fields = ["track_title", "track_artist"]


@admin.register(PlaylistLog)
class PlaylistLogAdmin(admin.ModelAdmin):
    list_display = ["date", "hour", "status", "schedule_profile", "generated_at"]
    list_filter = ["status", "schedule_profile", "date"]
    # Provenance is a record of what happened at generation time.
    readonly_fields = ["schedule_profile"]
    inlines = [LogItemInline]


_ANALYSIS_CONFIG_AUDIT_FIELDS = ("cue_out_playout",)
_ANALYSIS_CONFIG_APPLY_MODES = {
    # The engine reads it when it loads a Track and keeps the answer for that occurrence.
    "cue_out_playout": "next_track_loaded_by_engine",
}


@admin.register(AnalysisConfig)
class AnalysisConfigAdmin(admin.ModelAdmin):
    readonly_fields = ("cue_out_playout_status",)
    radio_fields = {"cue_out_playout": admin.VERTICAL}
    fieldsets = [
        ("Detection Thresholds", {
            "fields": [
                "next_start_threshold_db",
                "cue_in_threshold_db",
                "cue_in_min_seconds",
            ],
        }),
        ("Cue Out Detection", {
            "fields": ["cue_out_mode", "cue_out_threshold_db"],
            "description": "Detection decides whether analysis WRITES an automatic Cue Out. Whether the audio engine "
                            "uses it is decided separately under Cue Out Playout. "
                            "It marks where the final silence of a track begins, keeping 0.05 s after the last sound. A tail "
                            "shorter than 0.5 s gets no Cue Out, and neither does a file that is silent throughout. "
                            "Changing these settings "
                            "moves no existing cue point. To apply them, use Update Cue Points or Reanalyze All "
                            "Tracks on the Categories page, or Reset Cue Points or Reanalyze Track on a track. "
                            "Locked cue points are kept.",
        }),
        ("Cue Out Playout", {
            "fields": ["cue_out_playout", "cue_out_playout_status"],
            "description": "Playout decides whether the audio engine HONORS a Track's Cue Out, automatic or set by hand. "
                            "Off, every Track plays to the end of its file. Changing it needs no restart and no "
                            "reanalysis, and changes no cue point. Follow legacy configuration uses "
                            "PLAYOUT_CUE_OUT_ENABLED from the station's .env file; Enabled and Disabled ignore it.",
        }),
        ("Analysis Parameters", {
            "fields": [
                "analysis_sample_rate",
                "analysis_window_seconds",
                "waveform_points",
            ],
            "description": "With the default 4410 Hz and 0.05 s, analysis uses a shorter window for short "
                            "audio: 0.01 s under 20 seconds and 0.02 s under 50 seconds. If either value is "
                            "changed, the values here are used for every length.",
        }),
        ("Waveform Display", {
            "fields": [
                "waveform_left_color",
                "waveform_right_color",
            ],
            "description": "Track detail pages show a stereo L/R split waveform "
                            "(zero-amplitude line centered, left channel drawn "
                            "upward, right channel drawn downward).",
        }),
    ]

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name in ("waveform_left_color", "waveform_right_color"):
            kwargs["widget"] = forms.TextInput(attrs={"type": "color"})
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        before = (_persisted_singleton_config_snapshot(AnalysisConfig, obj, _ANALYSIS_CONFIG_AUDIT_FIELDS)
                  if change else None)
        super().save_model(request, obj, form, change)
        _audit_library_singleton_config_change(
            request=request, action="update" if change else "create", before=before,
            after=_current_singleton_config_snapshot(obj, _ANALYSIS_CONFIG_AUDIT_FIELDS),
            fields=_ANALYSIS_CONFIG_AUDIT_FIELDS, title="Analysis configuration updated",
            object_type="library.AnalysisConfig", object_name="Analysis Configuration",
            apply_modes=_ANALYSIS_CONFIG_APPLY_MODES,
        )

    # -- what the SAVED settings mean (never the unsaved form) ---------------

    _SOURCES = {"admin": "this page", "env": "the station's .env file"}

    @staticmethod
    def _status(pairs):
        return format_html("<table>{}</table>", format_html_join("", "<tr><th>{}</th><td>{}</td></tr>", pairs))

    @staticmethod
    def _saved():
        return AnalysisConfig.objects.filter(pk=1).first()

    @admin.display(description="In effect")
    def cue_out_playout_status(self, obj):
        from library.services import engine_restart_safety, playout_end

        enabled, source = playout_end.setting(self._saved())
        engine = "unknown: the engine is not reporting"
        state = engine_restart_safety.read_engine_state()[0] or {}
        stamp = state.get("timestamp")
        fresh = (isinstance(stamp, (int, float))
                 and abs(timezone.now().timestamp() - stamp) <= engine_restart_safety.ENGINE_STATE_MAX_AGE_SECONDS)
        if fresh and isinstance(state.get("cue_out_playout"), bool):
            engine = "enabled" if state["cue_out_playout"] else "disabled"
            if state.get("cue_out_playout_source") in self._SOURCES:
                engine += f", decided by {self._SOURCES[state['cue_out_playout_source']]}"
        return self._status([
            ("Cue Out playout", "enabled" if enabled else "disabled"),
            ("Decided by", self._SOURCES[source]),
            ("Engine, when it last loaded a Track", engine),
            (".env file (this web process)", "enabled" if playout_end.environment_setting() else "disabled"),
        ])

    def has_add_permission(self, request):
        return not AnalysisConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj = AnalysisConfig.load()
        return HttpResponseRedirect(
            reverse("admin:library_analysisconfig_change", args=[obj.pk])
        )


class RotationPolicyCategoryInline(admin.TabularInline):
    model = RotationPolicyCategory
    extra = 1
    verbose_name_plural = "Category exceptions (music categories only; empty = as above)"


_ROTATION_POLICY_FIELDS = (*(f"weight_{level}" for level in range(6)), "never_played_factor", "dormant_factor", "new_music_factor",
                           "promotion", "window_days", "debut_days", "target_spins", "target_days", "max_share")


@admin.register(RotationPolicy)
class RotationPolicyAdmin(admin.ModelAdmin):
    change_form_template = "admin/library/rotationpolicy/change_form.html"
    inlines = [RotationPolicyCategoryInline]
    fieldsets = [
        ("What each Track weight counts for", {
            "fields": [tuple(f"weight_{level}" for level in range(6))],
            "description": "These apply to the whole station at once: to every music and non-music category, from the next hour that "
                           "is built. Hours that are already built stay as they are, and no Track's own weight changes. A Track "
                           "with twice the number is drawn twice as often as another of its category that is otherwise equal; "
                           "if all Tracks of a category have the same weight, nothing changes there. Separation, holds and "
                           "blocked hours always come first. Nothing needs a restart.",
        }),
        ("Rest", {
            "fields": [("never_played_factor", "dormant_factor")],
            "description": "On top of the time since a Track last played, which always counts. Only one of these two can apply.",
        }),
        ("New music", {
            "fields": ["promotion", ("new_music_factor", "window_days"), ("target_spins", "target_days", "debut_days"), "max_share"],
            "description": "Off until you switch it on. Only music categories take part, and a Track must be eligible for the slot "
                           "like any other. The targets apply to targeted exposure, also in Hybrid, and are a best effort: "
                           "Hybrid uses all these settings together, with one share for both. "
                           "Reports, New Music Performance shows which Tracks cannot reach theirs, and why.",
        }),
    ]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        return HttpResponseRedirect(reverse("admin:library_rotationpolicy_change", args=[RotationPolicy.ensure().pk]))

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        preset = _ROTATION_PRESETS.get(request.POST.get("_preset", ""))
        if preset is None:
            return super().changeform_view(request, object_id, form_url, extra_context)
        if not self.has_change_permission(request):
            raise PermissionDenied
        name, multipliers, recency = preset
        with transaction.atomic():
            obj = RotationPolicy.objects.select_for_update().get(pk=RotationPolicy.ensure().pk)
            for field, value in {**{f"weight_{n}": value for n, value in enumerate(multipliers)}, **recency}.items():
                setattr(obj, field, value)
            self.save_model(request, obj, None, True)
            self.log_change(request, obj, f"Loaded {name}.")
        messages.success(request, f"Loaded {name}. It applies from the next hour that is built; promotion is as it was.")
        return HttpResponseRedirect(reverse("admin:library_rotationpolicy_change", args=[obj.pk]))

    def save_model(self, request, obj, form, change):
        before = _persisted_singleton_config_snapshot(RotationPolicy, obj, _ROTATION_POLICY_FIELDS)
        super().save_model(request, obj, form, change)
        _audit_library_singleton_config_change(
            request=request, action="update", before=before,
            after=_current_singleton_config_snapshot(obj, _ROTATION_POLICY_FIELDS), fields=_ROTATION_POLICY_FIELDS,
            title="Rotation weights and new music changed", object_type="RotationPolicy", object_name=str(obj),
            apply_modes=dict.fromkeys(_ROTATION_POLICY_FIELDS, "next_log_build"))


_ROTATION_PRESETS = {
    "defaults": ("the default weights and rest factors", rotation_policy.DEFAULT_MULTIPLIERS, rotation_policy.DEFAULT_RECENCY),
    "legacy": ("the weighting used before r0198", rotation_policy.LEGACY_MULTIPLIERS, rotation_policy.LEGACY_RECENCY),
}


@admin.register(RecencyConfig)
class RecencyConfigAdmin(admin.ModelAdmin):
    fieldsets = [
        ("Global Defaults", {
            "fields": ["artist_separation", "title_separation"],
            "description": "These apply to all categories unless overridden on the category itself.",
        }),
    ]

    def has_add_permission(self, request):
        return not RecencyConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj = RecencyConfig.load()
        return HttpResponseRedirect(
            reverse("admin:library_recencyconfig_change", args=[obj.pk])
        )


_UITHEME_COLOR_FIELDS = {
    "bg_dark", "bg_darker", "panel_bg", "accent", "accent_soft",
    "text_main", "text_muted", "danger", "border_subtle", "nav_clock_color",
    "deck_text_shadow_color", "deck_startsat_color", "deck_pill_text_color",
    "current_item_outline_color",
}


@admin.register(UITheme)
class UIThemeAdmin(admin.ModelAdmin):
    fieldsets = [
        ("Branding", {
            "fields": ["logo", "station_logo"],
            "description": "logo is the product/Administration identity (Django "
                            "Admin header only). station_logo is what ordinary "
                            "station pages and login/welcome screens show. Each "
                            "falls back to the bundled IsadoraAir logo when blank.",
        }),
        ("Palette", {
            "fields": [
                "bg_dark", "bg_darker", "panel_bg",
                "accent", "accent_soft",
                "text_main", "text_muted",
                "danger", "border_subtle",
            ],
            "description": "Any valid CSS color value (hex, rgb(), or rgba()).",
        }),
        ("Nav Bar Clock", {
            "fields": ["nav_clock_font_size", "nav_clock_font_weight", "nav_clock_color"],
        }),
        ("Deck Overlay (album art)", {
            "fields": [
                "deck_text_shadow_color", "deck_startsat_color", "deck_pill_text_color",
                "default_album_art", "hosted_album_art_base_url",
            ],
            "description": "Deck title/artist/pills/etc. now render on top of "
                            "album art — these control the drop shadow that "
                            "keeps them readable, plus dedicated colors for "
                            "the \"Starts at\" text and the pill row. Together, "
                            "default_album_art and hosted_album_art_base_url "
                            "define the station's album-art fallback policy: "
                            "hosted art (if configured) is checked before "
                            "Deezer/iTunes, and default_album_art shows on a "
                            "deck when nothing in the lookup chain matches.",
        }),
        ("Console / Remote DJ — Log Display", {
            "fields": ["show_played_items", "played_item_darkening", "current_item_outline_color"],
            "description": "Station-wide; applies to both the Console and the "
                            "Remote DJ page on their next reload.",
        }),
        ("Deck Transport Buttons", {
            "fields": ["deck_transport_disabled_opacity"],
            "description": "Eject/play/pause buttons on each deck panel. Icon "
                            "color follows Palette's text_main (accent on "
                            "hover) above; this only controls how faded they "
                            "look while disabled.",
        }),
    ]

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name in _UITHEME_COLOR_FIELDS:
            kwargs["widget"] = RGBAColorWidget
        elif db_field.name == "played_item_darkening":
            kwargs["widget"] = OpacitySliderWidget(
                low_label="original category colour", high_label="black", aria_label="Played item darkening")
        elif db_field.name == "deck_transport_disabled_opacity":
            kwargs["widget"] = OpacitySliderWidget(
                low_label="invisible", high_label="fully opaque", aria_label="Disabled transport button opacity")
        # r0083 -- display-only labels distinguishing the two logo roles.
        # Admin-form `label`, never the model's own verbose_name: a
        # verbose_name change shows up in AlterField's deconstruct() and
        # would make Update Center's migration classifier treat this as
        # a database-affecting change (manual), when it is really the
        # exact same kind of pure-display metadata as help_text (which
        # IS on the classifier's approved list). See
        # updatecenter/management/commands/updatecenter_probe.py's own
        # _NON_DATABASE_FIELD_METADATA.
        if db_field.name == "logo":
            kwargs["label"] = "IsadoraAir / Administration logo"
        elif db_field.name == "station_logo":
            kwargs["label"] = "Station logo"
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def has_add_permission(self, request):
        return not UITheme.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj = UITheme.load()
        return HttpResponseRedirect(
            reverse("admin:library_uitheme_change", args=[obj.pk])
        )


@admin.register(LogFillConfig)
class LogFillConfigAdmin(admin.ModelAdmin):
    fieldsets = [
        ("Fill Strategy", {
            "fields": ["strategy", "fallback_category"],
            "description": "When a built log falls short of a full hour "
                            "(e.g. a playlist or rotation runs out early), "
                            "keep re-picking from this category — "
                            "respecting recency rules — until the hour is "
                            "filled as tightly as possible.",
        }),
    ]
    autocomplete_fields = ["fallback_category"]

    def has_add_permission(self, request):
        return not LogFillConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj = LogFillConfig.load()
        return HttpResponseRedirect(
            reverse("admin:library_logfillconfig_change", args=[obj.pk])
        )


_HOUR_REFILL_POLICY_AUDIT_FIELDS = (
    "enabled", "capture_request_substitution", "capture_operator_eject", "capture_start_next",
    "capture_automatic_skip", "capture_media_failure", "capture_operator_swap", "capture_interrupted_playback",
    "capture_media_hold", "dry_run_only", "install_arming",
)
_HOUR_REFILL_APPLY_MODES = {
    # The engine's runner re-reads the row every 15 s; evidence capture
    # re-reads it every 30 s. Every install transaction re-reads it under a
    # row lock before writing, so turning installation off is never missed.
    "enabled": "next_hour_refill_runner_check",
    "capture_request_substitution": "next_hour_refill_runner_check",
    "capture_operator_eject": "next_hour_refill_runner_check",
    "capture_start_next": "next_hour_refill_runner_check",
    "capture_automatic_skip": "next_hour_refill_runner_check",
    "capture_media_failure": "next_hour_refill_runner_check",
    "capture_media_hold": "next_hour_refill_runner_check",
    "capture_operator_swap": "next_queue_swap_and_hour_refill_runner_check",
    "capture_interrupted_playback": "next_engine_start_and_hour_refill_runner_check",
    "dry_run_only": "next_hour_refill_runner_check_and_every_install_transaction",
    "install_arming": "next_hour_refill_runner_check_and_every_install_transaction",
}


class HourRefillPolicyForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "capture_media_hold" in self.fields:                 # not for a view-only account
            self.fields["capture_media_hold"].required = False  # a page of the earlier release does not send it: it stays as it is

    class Meta:
        model = HourRefillPolicy
        fields = list(_HOUR_REFILL_POLICY_AUDIT_FIELDS)
        labels = {
            "enabled": "Hour refill enabled (master switch)",
            "capture_request_substitution": "Request-substitution cause",
            "capture_operator_eject": "Operator Eject cause",
            "capture_start_next": "Start Next cause",
            "capture_automatic_skip": "Automatic skip cause",
            "capture_media_failure": "Media failure cause",
            "capture_operator_swap": "Song Swap cause",
            "capture_interrupted_playback": "Interrupted Playback Recovery cause",
            "capture_media_hold": "On Hold cause",
        }
        widgets = {"install_arming": forms.RadioSelect, "capture_media_hold": forms.RadioSelect}
        help_texts = {
            "capture_start_next": "A completed Start Next fade that cut a scheduled music song short and "
                                  "started the next item. Overlap, start-only, fade to silence, Manual and "
                                  "live-microphone (studio or Remote DJ) transitions are never causes; a "
                                  "connected Remote DJ with the mic off does not prevent one.",
            "capture_automatic_skip": "A scheduled music song skipped because its media file is missing. Poison "
                                      "guards, deleted tracks and other refusals are never causes.",
            "capture_media_failure": "A specific media/decoder error that ended a scheduled music song before or "
                                     "after it started. Watchdog stalls, early ends and transport errors are "
                                     "never causes.",
            "capture_operator_swap": "An operator Swap in the Console queue that leaves a music slot shorter than the "
                                     "song it was scheduled with. Swapping the original back, or choosing one at "
                                     "least as long, leaves no cause.",
            "capture_interrupted_playback": "A scheduled music song that a power loss or crash cut off and that the "
                                            "restarted engine did not resume in the same hour. Orderly restarts and "
                                            "resumed songs are never causes.",
            "capture_media_hold": "A scheduled music song that was passed over because an operator holds its Track for "
                                  "repair or replacement. The hold alone is never a cause, nor is one placed while the song "
                                  "is loaded or playing. Follow keeps the behavior of earlier releases.",
        }

    def clean(self):
        from library.services.hour_refill_status import dry_run_gate_present

        data = super().clean()
        if data.get("dry_run_only") is False and dry_run_gate_present():
            raise forms.ValidationError({
                "dry_run_only": "This station's database still enforces observation only: the reviewed "
                                "gate migration (library 0096) has not been applied here.",
            })
        return data


@admin.register(HourRefillPolicy)
class HourRefillPolicyAdmin(admin.ModelAdmin):
    """Roadmap 2.27 Phase D: the hour-refill switches plus a read-only
    status panel. Model view/change permissions apply, as for other config."""
    form = HourRefillPolicyForm
    change_list_template = "admin/library/hourrefillpolicy/change_list.html"
    readonly_fields = ("mode_display", "gates_display", "rules_display", "runner_display",
                       "last_outcome_display", "counters_display", "recent_installs_display")
    fieldsets = [
        ("Switches", {
            "fields": ["enabled", "capture_request_substitution", "capture_operator_eject", "capture_start_next",
                       "capture_automatic_skip", "capture_media_failure", "capture_operator_swap",
                       "capture_interrupted_playback", "capture_media_hold", "dry_run_only", "install_arming"],
            "description": "Off by default. The master switch also controls cause evidence capture. A cause set "
                           "drives a refill only if every cause type in it is switched on. Tracks are installed only "
                           "with the master switch on, Observation only unchecked and installation allowed. Changes "
                           "need no restart: the engine follows within 15 seconds and checks again before every write.",
        }),
        ("Status", {"fields": ["mode_display", "gates_display", "runner_display", "last_outcome_display",
                               "counters_display"]}),
        ("Fixed rules (v1)", {"fields": ["rules_display"]}),
        ("Recent committed installs", {
            "fields": ["recent_installs_display"],
            "description": "Committed means rows were written to the log. Only an existing play record "
                           "shows that a row aired.",
        }),
    ]

    def has_add_permission(self, request):
        return not HourRefillPolicy.objects.exists() and super().has_add_permission(request)

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        # Never creates the row on a GET: a missing row means Off.
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        obj = HourRefillPolicy.objects.filter(pk=1).first()
        if obj is not None:
            return HttpResponseRedirect(reverse("admin:library_hourrefillpolicy_change", args=[obj.pk]))
        context = {
            **(extra_context or {}),
            "title": "Hour Refill Policy — Off: no policy row",
            "hour_refill_no_policy": True,
            "hour_refill_status_sections": (
                ("Mode (saved settings)", self.mode_display(None)),
                ("Install gates", self.gates_display(None)),
                ("Runner", self.runner_display(None)),
                ("Last outcome", self.last_outcome_display(None)),
                ("Counters since engine start", self.counters_display(None)),
                ("Fixed rules (v1)", self.rules_display(None)),
                ("Recent committed installs", self.recent_installs_display(None)),
            ),
        }
        return super().changelist_view(request, extra_context=context)

    def save_model(self, request, obj, form, change):
        before = (_persisted_singleton_config_snapshot(HourRefillPolicy, obj, _HOUR_REFILL_POLICY_AUDIT_FIELDS)
                  if change else None)
        super().save_model(request, obj, form, change)
        _audit_library_singleton_config_change(
            request=request, action="update" if change else "create", before=before,
            after=_current_singleton_config_snapshot(obj, _HOUR_REFILL_POLICY_AUDIT_FIELDS),
            fields=_HOUR_REFILL_POLICY_AUDIT_FIELDS, title="Hour refill policy updated",
            object_type="library.HourRefillPolicy", object_name="Hour Refill Policy",
            apply_modes=_HOUR_REFILL_APPLY_MODES,
        )

    # -- read-only status panel ---------------------------------------------

    @staticmethod
    def _rows(pairs):
        return format_html(
            '<table class="hour-refill-status">{}</table>',
            mark_safe("".join(str(format_html("<tr><th>{}</th><td>{}</td></tr>", k, v)) for k, v in pairs)),
        )

    def _saved(self, obj):
        return HourRefillPolicy.objects.filter(pk=obj.pk).first() if obj is not None and obj.pk else None

    def _runner(self):
        from library.services.hour_refill_status import read_runner_status

        return read_runner_status()

    @admin.display(description="Mode (saved settings)")
    def mode_display(self, obj):
        from library.services.hour_refill_status import MODE_LABELS, mode_code

        saved = self._saved(obj)
        enabled = "yes" if saved and saved.enabled else "no"
        dry_run = "yes" if saved is None or saved.dry_run_only else "no"
        return self._rows([
            ("Mode", MODE_LABELS[mode_code(saved)]),
            ("Master switch", enabled),
            ("Observation only (dry run)", dry_run),
            ("Request-substitution cause", "on" if saved and saved.capture_request_substitution else "off"),
            ("Operator Eject cause", "on" if saved and saved.capture_operator_eject else "off"),
            ("Start Next cause", "on" if saved and saved.capture_start_next else "off"),
            ("Automatic skip cause", "on" if saved and saved.capture_automatic_skip else "off"),
            ("Media failure cause", "on" if saved and saved.capture_media_failure else "off"),
            ("Song Swap cause", "on" if saved and saved.capture_operator_swap else "off"),
            ("Interrupted Playback Recovery cause", "on" if saved and saved.capture_interrupted_playback else "off"),
            ("On Hold cause", ("on" if saved.hold_enabled(saved.capture_media_hold, saved.capture_automatic_skip) else "off")
             + (", follows Automatic skip" if saved.capture_media_hold not in ("on", "off") else "") if saved else "off"),
        ])

    @admin.display(description="Install gates")
    def gates_display(self, obj):
        from library.services.hour_refill_arming import host_armed
        from library.services.hour_refill_status import SOURCE_LABELS, arming, dry_run_gate_present

        doc, freshness = self._runner()
        engine_allowed = "unknown"
        if doc and freshness == "fresh":
            policy = doc.get("policy") or {}
            # An engine from before the Installation setting reports only the .env flag.
            engine_allowed = "yes" if policy.get("install_armed", policy.get("host_armed")) else "no"
            if policy.get("arming_source") in SOURCE_LABELS:
                engine_allowed += f", decided by {SOURCE_LABELS[policy['arming_source']]}"
        allowed, source = arming(self._saved(obj))
        return self._rows([
            ("Database dry-run gate", "present: installation impossible (migration 0096 not applied)"
             if dry_run_gate_present() else "removed by reviewed migration 0096"),
            ("Installation allowed (saved settings)", "yes" if allowed else "no"),
            ("Decided by", SOURCE_LABELS[source]),
            ("Installation allowed (as the engine reports)", engine_allowed),
            ("Legacy .env flag (this web process)", "on" if host_armed() else "off"),
        ])

    @admin.display(description="Rules")
    def rules_display(self, obj):
        from library.services.hour_refill_causality import REQUEST_MUSIC_TRIGGER_THRESHOLD_SECONDS
        from library.services.hour_refill_install import (
            INSERTION_LEAD_SECONDS, SAFETY_BUDGET_BASE_SECONDS, SAFETY_BUDGET_PER_ITEM_SECONDS,
        )
        from library.services.hour_refill_projection import (
            AUTOMATIC_SKIP_MUSIC_TRIGGER_THRESHOLD_SECONDS, EJECT_MUSIC_TRIGGER_THRESHOLD_SECONDS,
            INTERRUPTED_PLAYBACK_MUSIC_TRIGGER_THRESHOLD_SECONDS, MEDIA_FAILURE_MUSIC_TRIGGER_THRESHOLD_SECONDS,
            OPERATOR_SWAP_MUSIC_TRIGGER_THRESHOLD_SECONDS,
            START_NEXT_MUSIC_TRIGGER_THRESHOLD_SECONDS,
        )

        return self._rows([
            ("Request or mixed causes", f"net shortage greater than {REQUEST_MUSIC_TRIGGER_THRESHOLD_SECONDS} s"),
            ("Eject causes only", f"net shortage greater than {EJECT_MUSIC_TRIGGER_THRESHOLD_SECONDS} s"),
            ("Start Next causes, alone or with Eject",
             f"net shortage greater than {START_NEXT_MUSIC_TRIGGER_THRESHOLD_SECONDS} s"),
            ("Any automatic skip, On Hold or media failure cause",
             f"net shortage greater than "
             f"{max(AUTOMATIC_SKIP_MUSIC_TRIGGER_THRESHOLD_SECONDS, MEDIA_FAILURE_MUSIC_TRIGGER_THRESHOLD_SECONDS)} s"),
            ("Any Song Swap cause", f"net shortage greater than {OPERATOR_SWAP_MUSIC_TRIGGER_THRESHOLD_SECONDS} s"),
            ("Any Interrupted Playback Recovery cause",
             f"net shortage greater than {INTERRUPTED_PLAYBACK_MUSIC_TRIGGER_THRESHOLD_SECONDS} s"),
            ("Insertion lead", f"{INSERTION_LEAD_SECONDS:g} s: provisional engineering margin, not measured"),
            ("Reserve after the install", f"{SAFETY_BUDGET_BASE_SECONDS:g} s + {SAFETY_BUDGET_PER_ITEM_SECONDS:g} s "
                                          "per item: provisional engineering margin, not measured"),
            ("At most", "two music tracks plus one optional PSA, tail append or before a closing block"),
        ])

    @admin.display(description="Runner")
    def runner_display(self, obj):
        from library.services.hour_refill_status import ENGINE_MODE_LABELS

        doc, freshness = self._runner()
        if doc is None or freshness != "fresh":
            return self._rows([("State", f"unknown ({freshness} status)")])
        runner = doc.get("runner") or {}
        return self._rows([
            ("State", "running" if runner.get("running") else "stopped"),
            ("Engine mode", ENGINE_MODE_LABELS.get((doc.get("policy") or {}).get("mode"), "unknown")),
            ("Last check", runner.get("last_check_at") or "never"),
            ("Status written", doc.get("written_at")),
            ("PSA residual", doc.get("psa_residual", "unknown")),
        ])

    @admin.display(description="Last outcome")
    def last_outcome_display(self, obj):
        doc, freshness = self._runner()
        outcome = (doc or {}).get("last_outcome") if freshness == "fresh" else None
        if not outcome:
            return "none"
        keys = ("at", "kind", "status", "reasons", "mode", "log_id", "log_date", "log_hour", "cause_types",
                "cause_ids", "net_shortage_seconds", "threshold_seconds", "safety_budget_seconds",
                "residual_after_seconds", "residual_beyond_budget_seconds", "placement_mode", "track_ids",
                "category_ids", "installed_log_item_ids", "psa_status")
        return self._rows([(k, json.dumps(outcome[k]) if not isinstance(outcome[k], str) else outcome[k])
                           for k in keys if k in outcome and outcome[k] not in (None, [], {})])

    @admin.display(description="Counters since engine start")
    def counters_display(self, obj):
        doc, freshness = self._runner()
        if doc is None or freshness != "fresh":
            return "unknown"
        counters = doc.get("counters") or {}
        evidence = doc.get("evidence_counters") or {}
        dropped = sum(v for k, v in evidence.items() if k.startswith("dropped") or k == "snapshot_error")
        return self._rows([
            ("Installed (committed)", counters.get("installed", 0)),
            ("Advisory proposals", counters.get("advisory_proposals", 0)),
            ("Abstained", sum((doc.get("abstentions") or {}).values())),
            ("Checks skipped: policy off", counters.get("skipped_policy_off", 0)),
            ("Ordinary live fill owned the window", counters.get("live_fill_conflicts", 0)),
            ("Live-fill installs discarded for a refill", (doc.get("live_fill") or {}).get("legacy_discards", 0)),
            ("Evidence recorded / dropped", f"{evidence.get('recorded', 0)} / {dropped}"),
            ("Runner errors", counters.get("errors", 0)),
        ])

    @admin.display(description="Installs")
    def recent_installs_display(self, obj):
        from library.services.hour_refill_status import recent_installs

        rows = recent_installs()
        if not rows:
            return "none"
        lines = []
        for row in rows:
            items = ", ".join(
                f"item {i['log_item_id']} (track {i['track_id']}): "
                + (f"aired {timezone.localtime(i['aired_at']):%Y-%m-%d %H:%M:%S}" if i["aired_at"] else "no play record")
                for i in row["items"])
            lines.append(format_html(
                "<li>{} &middot; log {} ({} {}:00) &middot; {} &middot; committed (not proof of air) &middot; {}</li>",
                timezone.localtime(row["committed_at"]).strftime("%Y-%m-%d %H:%M:%S"), row["log_id"],
                row["log_date"], row["log_hour"], row["placement_mode"], items))
        return format_html("<ul>{}</ul>", mark_safe("".join(str(line) for line in lines)))


@admin.register(UploadConfig)
class UploadConfigAdmin(admin.ModelAdmin):
    fieldsets = [
        ("Batch Limits", {
            "fields": ["max_batch_size_mb"],
            "description": "Applies to the drag-and-drop track upload page "
                            "(/library/import/). Can't exceed nginx's own "
                            "hard ceiling (client_max_body_size) -- see "
                            "/etc/nginx/sites-available/isadoraair.",
        }),
        ("Media Upload History", {
            "fields": ["hidden_track_detection"],
            "description": "Upload history and import qualification are shown "
                            "under Reports > Media Upload History.",
        }),
    ]

    def has_add_permission(self, request):
        return not UploadConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj = UploadConfig.load()
        return HttpResponseRedirect(
            reverse("admin:library_uploadconfig_change", args=[obj.pk])
        )


@admin.register(StationTimeConfig)
class StationTimeConfigAdmin(admin.ModelAdmin):
    """Singleton: the station's operating timezone. Picks from every
    IANA zone the running Python knows about (~400+). Applied to
    every UI clock, the /schedule/ current-hour highlight, Coming Up
    ETAs, and event timestamps. Takes effect on the very next
    request -- no code edit, no gunicorn restart."""
    fieldsets = [
        (None, {
            "fields": ["timezone"],
            "description": (
                "Displayed times across the site are pinned to this "
                "timezone regardless of a viewer's device timezone. "
                "Stored data in the database stays UTC; only display "
                "shifts."
            ),
        }),
    ]

    def has_add_permission(self, request):
        return not StationTimeConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        from django.http import HttpResponseRedirect
        from django.urls import reverse
        obj = StationTimeConfig.load()
        return HttpResponseRedirect(
            reverse("admin:library_stationtimeconfig_change", args=[obj.pk])
        )


class TuneInConfigForm(forms.ModelForm):
    """A row written before the endpoint column existed has NULL there, which means the secure default
    (TuneInConfig.effective_api_url). The form shows that effective value, so saving the row stores it
    explicitly; an empty field is refused, never read as "use the default"."""

    class Meta:
        model = TuneInConfig
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and self.instance.api_url is None:
            self.initial["api_url"] = self.instance.effective_api_url


@admin.register(TuneInConfig)
class TuneInConfigAdmin(admin.ModelAdmin):
    """Singleton: TuneIn AIR now-playing API credentials + push state.
    See TuneInConfig docstring; obtained by emailing TuneIn per
    https://tunein.com/broadcasters/api/. Pushes are driven by the
    isadoraair-tunein-push.timer (every 30s, no-op when nothing has
    changed since the last successful push)."""
    fieldsets = [
        ("Credentials", {
            "fields": ["station_id", "partner_id", "partner_key", "enabled", "api_url"],
            "description": (
                "Values from TuneIn's registration email. station_id must "
                "start with 's' (e.g. 's339896'). Uncheck `enabled` to pause "
                "pushes without deleting the credentials -- useful during "
                "diagnosis or a syndicated block."
            ),
        }),
        ("Push state (read-only)", {
            "fields": ["last_pushed_play_event_id", "last_pushed_at", "shown_push_status"],
            "description": (
                "Updated by the timer. last_pushed_play_event_id bumps only "
                "on a successful HTTP 2xx from TuneIn -- a transient failure "
                "leaves this alone so the next timer fire retries the same "
                "PlayEvent."
            ),
        }),
    ]
    form = TuneInConfigForm
    readonly_fields = ["last_pushed_play_event_id", "last_pushed_at", "shown_push_status"]
    exclude = ["last_push_status"]                  # never rendered raw: see shown_push_status

    @admin.display(description="Last push status")
    def shown_push_status(self, obj):
        from library.management.commands.push_tunein_nowplaying import safe_status
        return safe_status(obj.last_push_status) or "-"

    def has_add_permission(self, request):
        return not TuneInConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        from django.http import HttpResponseRedirect
        from django.urls import reverse
        obj = TuneInConfig.load()
        return HttpResponseRedirect(
            reverse("admin:library_tuneinconfig_change", args=[obj.pk])
        )


@admin.register(StationInfo)
class StationInfoAdmin(admin.ModelAdmin):
    """Singleton: station-identifying strings used in SoundExchange NCE
    reports. Empty is allowed (the NCE header row will just carry
    blanks), but you'll want to fill it in before submitting a real
    report. Editable without a restart -- next report generation
    picks up the new values.

    reports_env_link/reports_env_view (Phase 2, 2026-08-11): Reports
    storage directory (REPORTS_ROOT) is a separate, .env-backed setting
    surfaced here as the closest existing "system/station config" home
    -- this model already carries the licensor-facing metadata that
    feeds into generated reports. Same separate-sub-page pattern as
    CDRipConfigAdmin's library storage settings and monitoring/admin.py's
    Phase 1 SMTP settings; not injected into this ModelAdmin's own
    save_model()."""
    fieldsets = [
        (None, {
            "fields": ["legal_name", "call_letters", "stream_name"],
            "description": (
                "These strings appear in the header row of the SoundExchange "
                "NCE Report of Use (Reports page -> Generate). Not read by the "
                "playback engine or streaming encoders -- purely licensor-"
                "facing paperwork."
            ),
        }),
        ("Reports storage", {
            "fields": ["reports_env_link"],
            "description": "Where generated royalty/SoundExchange report files are "
                            "stored on disk -- stored in .env, not this database record.",
        }),
    ]
    readonly_fields = ["reports_env_link"]

    def has_add_permission(self, request):
        return not StationInfo.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        from django.http import HttpResponseRedirect
        from django.urls import reverse
        obj = StationInfo.load()
        return HttpResponseRedirect(
            reverse("admin:library_stationinfo_change", args=[obj.pk])
        )

    def get_urls(self):
        return [
            path(
                "reports-settings/",
                self.admin_site.admin_view(self.reports_env_view),
                name="library_stationinfo_reports_env",
            ),
            *super().get_urls(),
        ]

    @admin.display(description="Reports storage settings")
    def reports_env_link(self, obj):
        if obj is None or obj.pk is None:
            return "(save the configuration first)"
        url = reverse("admin:library_stationinfo_reports_env")
        return format_html(
            '<a class="button" href="{}">Edit reports storage settings</a> '
            '<span style="color:#888;font-size:0.85em;">Where generated report files live on disk.</span>',
            url,
        )

    def reports_env_view(self, request):
        obj = StationInfo.load()
        change_url = reverse("admin:library_stationinfo_change", args=[obj.pk])
        if request.method == "POST":
            self._handle_reports_env_post(request)
            return HttpResponseRedirect(reverse("admin:library_stationinfo_reports_env"))

        notices = []
        if RoyaltyReport.objects.exists():
            notices.append({
                "level": "warning",
                "text": (
                    "Existing reports are found by database row, not by scanning the "
                    "directory -- each report's file reference stays pointed at its "
                    "ORIGINAL location on disk. Changing Reports storage directory does "
                    "not move those files: previously generated reports will stop being "
                    "downloadable through the Reports page until their files are moved to "
                    "the new directory by hand. Reports generated after this change are "
                    "written to the new location."
                ),
            })
        context = env_admin.env_subform_context(
            request, ["REPORTS_ROOT"],
            title="Reports storage settings", change_url=change_url,
            admin_site=self.admin_site, model=self.model,
            extra={"notices": notices},
        )
        return TemplateResponse(request, "admin/env_subform.html", context)

    def _handle_reports_env_post(self, request):
        values = {"REPORTS_ROOT": request.POST.get("reports_root", "").strip()}
        env_admin.handle_env_subform_post(
            request, self.message_user, values,
            audit_title="Reports environment configuration updated",
            audit_category="library",
            dedupe_key="library|reports-env-updated",
            restart_check_keys=["REPORTS_ROOT"],
        )


_LIBRARY_ENV_KEYS = ["MUSICBRAINZ_CONTACT", "LIBRARY_ROOT", "WAVEFORMS_DIR"]


@admin.register(CDRipConfig)
class CDRipConfigAdmin(admin.ModelAdmin):
    """library_env_link/library_env_view (Phase 2, 2026-08-11): MusicBrainz
    contact, Library root, and Waveforms directory are stored in .env
    (isadoraair/env_config.py), not on this model -- surfaced here via a
    separate sub-page (isadoraair/env_admin.py's shared helper, same
    pattern as monitoring/admin.py's Phase 1 SMTP sub-page) rather than
    injected into this ModelAdmin's own save_model(), so a DB save and
    an .env write are never conflated into one false-atomic operation."""
    fieldsets = [
        ("Drive", {
            "fields": ["device", "drive_read_offset"],
            "description": "The optical drive on the box, and its "
                           "AccurateRip read offset. If you replace the "
                           "drive, look up the new model's offset at "
                           "accuraterip.com/driveoffsets.htm and update "
                           "the value here -- no redeploy needed. "
                           "This install ships with hp PLDS DVDRW "
                           "DU8AESH which uses offset +6.",
        }),
        ("Rip pipeline", {
            "fields": ["staging_root", "require_accurate_rip"],
        }),
        ("Library storage", {
            "fields": ["library_env_link"],
            "description": "MusicBrainz contact, Library root, and Waveforms "
                            "directory -- stored in .env, not this database record.",
        }),
    ]
    readonly_fields = ["library_env_link"]

    def has_add_permission(self, request):
        return not CDRipConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj = CDRipConfig.load()
        return HttpResponseRedirect(
            reverse("admin:library_cdripconfig_change", args=[obj.pk])
        )

    def get_urls(self):
        return [
            path(
                "library-settings/",
                self.admin_site.admin_view(self.library_env_view),
                name="library_cdripconfig_library_env",
            ),
            *super().get_urls(),
        ]

    @admin.display(description="Library storage settings")
    def library_env_link(self, obj):
        if obj is None or obj.pk is None:
            return "(save the configuration first)"
        url = reverse("admin:library_cdripconfig_library_env")
        return format_html(
            '<a class="button" href="{}">Edit library storage settings</a> '
            '<span style="color:#888;font-size:0.85em;">'
            "MusicBrainz contact, Library root, and Waveforms directory."
            "</span>",
            url,
        )

    def library_env_view(self, request):
        obj = CDRipConfig.load()
        change_url = reverse("admin:library_cdripconfig_change", args=[obj.pk])
        if request.method == "POST":
            self._handle_library_env_post(request)
            return HttpResponseRedirect(reverse("admin:library_cdripconfig_library_env"))

        notices = []
        if Track.objects.exists():
            notices.append({
                "level": "warning",
                "text": (
                    "Track.filepath already stores each track's own full absolute path -- "
                    "changing Library root does NOT move or break existing tracks' playback; "
                    "each row still points at wherever its file already is. It DOES mean: "
                    "newly imported or uploaded files land under the NEW root while existing "
                    "files stay under the old one (a split library across two trees going "
                    "forward), and library-maintenance tools that scan Library root "
                    "(check_categories, find_category_drift, the CD-rip destination) will "
                    "only see files under the NEW root -- everything still under the old root "
                    "becomes invisible to those tools, even though it still plays fine."
                ),
            })
        context = env_admin.env_subform_context(
            request, _LIBRARY_ENV_KEYS,
            title="Library storage settings", change_url=change_url,
            admin_site=self.admin_site, model=self.model,
            extra={"notices": notices},
        )
        return TemplateResponse(request, "admin/env_subform.html", context)

    def _handle_library_env_post(self, request):
        values = {
            "MUSICBRAINZ_CONTACT": request.POST.get("musicbrainz_contact", "").strip(),
            "LIBRARY_ROOT": request.POST.get("library_root", "").strip(),
            "WAVEFORMS_DIR": request.POST.get("waveforms_dir", "").strip(),
        }
        env_admin.handle_env_subform_post(
            request, self.message_user, values,
            audit_title="Library environment configuration updated",
            audit_category="library",
            dedupe_key="library|env-updated",
            restart_check_keys=_LIBRARY_ENV_KEYS,
        )


@admin.register(RemoteDJConfig)
class RemoteDJConfigAdmin(admin.ModelAdmin):
    fieldsets = [
        (None, {
            "fields": ["enabled"],
            "description": "Master switch for Remote DJ over WebRTC. While "
                            "off, engine.py's pipeline is completely "
                            "unchanged and the signaling server doesn't "
                            "start -- flipping this on requires an engine "
                            "restart to take effect.",
        }),
        ("WebRTC/ICE", {
            "fields": ["stun_server", "ice_udp_min_port", "ice_udp_max_port"],
        }),
        ("Reconnect / recovery", {
            "fields": ["reconnect_grace_seconds", "auto_reconnect_enabled"],
            "description": "How long a transient transport loss is given "
                            "to recover before the engine finalizes the "
                            "session and frees the slot. Applies "
                            "immediately to the next reconnect grace "
                            "timer -- no restart required. Automatic "
                            "reconnect (off by default) lets the DJ's browser "
                            "start a NEW session after a lost session has "
                            "ended; it is re-checked before every attempt.",
        }),
    ]

    def has_add_permission(self, request):
        return not RemoteDJConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj = RemoteDJConfig.load()
        return HttpResponseRedirect(
            reverse("admin:library_remotedjconfig_change", args=[obj.pk])
        )

    def save_model(self, request, obj, form, change):
        before = (
            _persisted_singleton_config_snapshot(
                RemoteDJConfig, obj, _REMOTE_DJ_CONFIG_AUDIT_FIELDS
            )
            if change else None
        )
        super().save_model(request, obj, form, change)
        _audit_library_singleton_config_change(
            request=request,
            action="update" if change else "create",
            before=before,
            after=_current_singleton_config_snapshot(
                obj, _REMOTE_DJ_CONFIG_AUDIT_FIELDS
            ),
            fields=_REMOTE_DJ_CONFIG_AUDIT_FIELDS,
            title="Remote DJ configuration updated",
            object_type="library.RemoteDJConfig",
            object_name="Remote DJ Configuration",
            apply_modes=_REMOTE_DJ_APPLY_MODES,
            redacted_fields={"stun_server"},
            restart_fields={"enabled"},
        )


class NavMenuChildInline(SortableTabularInline):
    # Self-referential inline: children of the parent NavMenuItem being
    # edited. fk_name is required since Django can't infer which FK to
    # NavMenuItem to use for the inline relation on a self-referential
    # model (there's only one here, but the ORM still needs it spelled
    # out explicitly).
    model = NavMenuItem
    fk_name = "parent"
    extra = 1
    fields = ["label", "url_name", "custom_url", "extra_active_view_names", "enabled", "open_in_new_tab"]


@admin.register(GroupAccess)
class GroupAccessAdmin(admin.ModelAdmin):
    """Standalone Group Access admin. ALSO surfaced as an inline on
    the auth.Group admin below (GroupAccessInline + GroupAdmin) so a
    fresh deployment can wire up permissions in one obvious place --
    edit the Group, configure access on the same page."""
    list_display = ("group", "priority", "landing_url")
    list_editable = ("priority", "landing_url")
    ordering = ("priority", "group__name")
    fieldsets = (
        (None, {
            "fields": ("group", "priority", "landing_url"),
            "description": (
                "Which auth.Group this row configures, where its members "
                "land after login (raw URL path, e.g. /library/), and "
                "how it competes with other groups for the landing choice "
                "(lower priority number wins)."
            ),
        }),
        ("Allowed request paths", {
            "fields": ("allowed_prefixes", "allowed_exact", "allowed_regex"),
            "description": (
                "One entry per line in each of the three lists. "
                "A member of this group can reach any request path in "
                "the UNION of the three lists. Middleware caches the "
                "computed set and invalidates on save."
            ),
        }),
    )


class GroupAccessInline(admin.StackedInline):
    """Inline GroupAccess on the auth.Group admin page. Optional
    -- a Group without a GroupAccess row is treated as 'not a
    recognized group' by the middleware (its members fall to the
    welcome page). Adding this inline row is how you grant a Group
    any privileges at all."""
    model = GroupAccess
    can_delete = True
    max_num = 1
    fields = ("priority", "landing_url", "allowed_prefixes", "allowed_exact", "allowed_regex")


# Re-register auth.Group's admin with our inline attached. Django ships
# a default GroupAdmin; we unregister and register a subclass so the
# access rows show up on the standard Groups page in admin. Uses import-
# time try/except so a fresh install that hasn't loaded auth yet doesn't
# blow up (auth is core to Django though; in practice this always runs).
try:
    from django.contrib.auth.admin import GroupAdmin
    from django.contrib.auth.models import Group as AuthGroup

    from authz.admin import GroupRoleInline

    class GroupAdminWithAccess(GroupAdmin):
        # GroupAccessInline (reachability) and GroupRoleInline
        # (capability, roadmap 2.5) shown on the same Group change page
        # -- deliberately two separate inlines/models, never merged,
        # per the 2.5 design: a URL being reachable must never itself
        # imply an operational capability.
        inlines = [GroupAccessInline, GroupRoleInline]

    admin.site.unregister(AuthGroup)
    admin.site.register(AuthGroup, GroupAdminWithAccess)
except Exception:
    # Django admin not fully wired yet -- next request will import
    # this module again after apps are ready. No blocking failure.
    pass


@admin.register(NavMenuItem)
class NavMenuItemAdmin(SortableAdminMixin, admin.ModelAdmin):
    # Top-level items only -- children are managed via the sortable inline
    # below, on their own parent's change form (same shape as
    # RotationSlotInline/PlaylistItemInline above), not mixed into this
    # changelist's own drag-reorder sequence.
    list_display = ["label", "resolved_url", "enabled", "open_in_new_tab", "child_count"]
    list_filter = ["enabled"]
    search_fields = ["label"]
    fields = ["label", "url_name", "custom_url", "extra_active_view_names", "enabled", "open_in_new_tab"]
    inlines = [NavMenuChildInline]

    def get_queryset(self, request):
        return super().get_queryset(request).filter(parent__isnull=True).annotate(_child_count=Count("children"))

    def get_extra_model_filters(self, request):
        return {"parent__isnull": True}

    @admin.display(description="Children", ordering="_child_count")
    def child_count(self, obj):
        return obj._child_count


# --- Password-setup invite for the built-in User admin ---
#
# Onboarding a new DJ (studio or remote) means creating a User with no
# password they know -- the admin User-add form still requires SOMETHING
# be typed into the password fields, but that value is never handed to
# the DJ. Instead of a manual "note the temp password down, tell them
# over the phone" step, this adds a button on the User change form that
# fires the exact same PasswordResetForm flow /password-reset/ uses --
# same email templates, same signed token, same expiry -- so the DJ's
# first-ever login is through the normal "set your password" page.
# Safe to click on ANY user (not just brand new ones): it's the same
# "forgot password" flow, so it just gives them a fresh way in.
admin.site.unregister(User)


class UserAddNoPasswordForm(forms.ModelForm):
    """Add-form for User with the password fields removed entirely --
    the account is created with set_unusable_password() so the ONLY way
    in is the invite email (or a future admin-triggered reset), never a
    password someone typed into this form and then had to relay to the
    DJ out of band."""
    class Meta:
        model = User
        fields = ("username", "first_name", "last_name", "email")

    def save(self, commit=True):
        user = super().save(commit=False)
        user.set_unusable_password()
        if commit:
            user.save()
        return user


@admin.register(User)
class InviteCapableUserAdmin(admin.ModelAdmin):
    # Mirrors django.contrib.auth.admin.UserAdmin's shape closely enough
    # for this project's needs (no groups/permissions editor customization
    # otherwise) while inserting the invite button into "Personal info"
    # right after email, and the invite status into the changelist.
    list_display = ["username", "email", "first_name", "last_name", "is_staff", "password_status"]
    list_filter = ["is_staff", "is_superuser", "is_active", "groups"]
    search_fields = ["username", "first_name", "last_name", "email"]
    ordering = ["username"]
    filter_horizontal = ["groups", "user_permissions"]
    form = DjangoUserChangeForm  # the real one -- read-only hash display + "change password" link
    # Roadmap 2.5B -- an operator looking at a talent account sees/edits
    # that person's show windows directly. Does NOT imply this account's
    # Role/capabilities -- those remain entirely on the Groups field
    # above; a TalentAssignment is temporal scope, never a grant.
    inlines = [TalentAssignmentInline]
    fieldsets = (
        (None, {"fields": ("username", "password")}),
        ("Personal info", {"fields": ("first_name", "last_name", "email", "invite_button")}),
        ("Permissions", {"fields": ("is_active", "is_staff", "is_superuser", "groups", "user_permissions")}),
        ("Important dates", {"fields": ("last_login", "date_joined")}),
    )
    # No password1/password2 -- add_form creates the account with
    # set_unusable_password() instead. Plain ModelAdmin doesn't know to
    # actually USE add_form/add_fieldsets on its own the way Django's
    # real UserAdmin does -- get_form()/get_fieldsets() below wire that
    # up explicitly (mirroring contrib.auth.admin.UserAdmin's own
    # pattern). Without this override, get_fieldsets() always returns
    # `fieldsets` regardless of add-vs-change, which made the ADD page
    # try to render "password" and "invite_button" through fields that
    # add_form never declared -- ModelAdmin's fieldset-driven form
    # builder then silently synthesized a PLAIN TEXT password field
    # from the raw model column instead of erroring, which is exactly
    # the footgun this whole feature exists to avoid. Caught via a real
    # Playwright add-user run before this could ship.
    add_form = UserAddNoPasswordForm
    add_fieldsets = (
        (None, {"fields": ("username", "first_name", "last_name", "email")}),
    )
    readonly_fields = ["invite_button"]

    def get_form(self, request, obj=None, **kwargs):
        if obj is None:
            kwargs["form"] = self.add_form
        return super().get_form(request, obj, **kwargs)

    def get_fieldsets(self, request, obj=None):
        if obj is None:
            return self.add_fieldsets
        return super().get_fieldsets(request, obj)

    def get_urls(self):
        return [
            path(
                "<int:user_id>/send-invite/",
                self.admin_site.admin_view(self.send_invite_view),
                name="auth_user_send_invite",
            ),
            *super().get_urls(),
        ]

    def send_invite_view(self, request, user_id):
        user = self.get_object(request, user_id)
        if user is None:
            self.message_user(request, "User not found.", level=messages.ERROR)
            return HttpResponseRedirect(reverse("admin:auth_user_changelist"))
        if not user.email:
            self.message_user(
                request, f"{user.username} has no email address on file -- add one first.",
                level=messages.ERROR,
            )
        else:
            form = InviteCapablePasswordResetForm({"email": user.email})
            if form.is_valid():
                form.save(
                    request=request,
                    use_https=request.is_secure(),
                    email_template_name="registration/password_reset_email.html",
                    subject_template_name="registration/password_reset_subject.txt",
                )
                self.message_user(request, f"Password setup email sent to {user.email}.")
            else:
                # Realistically only fires if the address is malformed --
                # PasswordResetForm.save() is a deliberate no-op (not an
                # error) for a well-formed address with no matching user,
                # to avoid leaking account existence.
                self.message_user(
                    request, f"Couldn't send: {user.email} doesn't look like a valid address.",
                    level=messages.ERROR,
                )
        return HttpResponseRedirect(reverse("admin:auth_user_change", args=[user_id]))

    @admin.display(description="Password setup")
    def invite_button(self, obj):
        if obj is None or obj.pk is None:
            return "(save the user first)"
        url = reverse("admin:auth_user_send_invite", args=[obj.pk])
        label = "Resend password setup email" if obj.has_usable_password() else "Send password setup email"
        return format_html(
            '<a class="button" href="{}">{}</a> '
            '<span style="color:#888;font-size:0.85em;">'
            "Sends the same link as “Forgot password?” on the login page."
            "</span>",
            url, label,
        )

    @admin.display(description="Password", boolean=True)
    def password_status(self, obj):
        return obj.has_usable_password()


@admin.register(EmailLog)
class EmailLogAdmin(admin.ModelAdmin):
    # Read-only audit trail -- rows are written only by
    # library.email_backend.LoggingSMTPBackend, never by hand.
    list_display = ["sent_at", "to", "subject", "success"]
    list_filter = ["success"]
    search_fields = ["to", "subject", "body"]
    readonly_fields = ["to", "from_email", "subject", "body", "success", "error", "sent_at"]
    fields = readonly_fields

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PlayEvent)
class PlayEventAdmin(admin.ModelAdmin):
    """Read-only view of the airplay ledger. Rows are written by the
    engine at authoritative air start and segment/occurrence close; the admin must never mutate them
    (per PlayEvent's docstring -- historical integrity for statutory
    reporting)."""

    list_display = ("started_at", "category_kind", "track_artist",
                    "track_title", "isrc", "duration_played_seconds",
                    "duration_evidence_state", "source")
    list_filter = ("category_kind", "source", "duration_evidence_state")
    search_fields = ("track_title", "track_artist", "isrc", "album_title")
    date_hierarchy = "started_at"
    ordering = ("-started_at",)

    readonly_fields = (
        "track", "track_title", "track_artist", "album_title", "record_label",
        "isrc", "category_kind", "source",
        "log_item_id_snapshot", "started_at", "ended_at",
        "duration_played_seconds", "duration_evidence_state",
    )
    fields = readonly_fields

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PlayEventSegment)
class PlayEventSegmentAdmin(admin.ModelAdmin):
    """Read-only generation-level evidence behind PlayEvent aggregates."""

    list_display = (
        "started_at", "play_event", "deck_slot", "deck_generation",
        "confirmed_duration_seconds", "evidence_state", "termination_reason",
    )
    list_filter = ("evidence_state", "start_reason", "termination_reason")
    search_fields = ("=play_event_id", "=log_item_id_snapshot", "=generation_id")
    ordering = ("-started_at",)
    readonly_fields = tuple(field.name for field in PlayEventSegment._meta.fields)
    fields = readonly_fields

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(MediaPlaybackIncident)
class MediaPlaybackIncidentAdmin(admin.ModelAdmin):
    """Read-only operational evidence and validator history."""

    list_display = (
        "detected_at", "track", "trigger", "slot", "deck_generation",
        "track_artist_snapshot", "track_title_snapshot",
        "validation_state", "classification", "filepath_snapshot",
        "validated_at", "notification_status",
    )
    list_filter = (
        "trigger", "validation_state", "classification", "notification_status", "slot",
        ("detected_at", admin.DateFieldListFilter),
    )
    search_fields = (
        "track_title_snapshot", "track_artist_snapshot", "filepath_snapshot",
        "runtime_commit", "gstreamer_error", "gstreamer_debug", "=track_id_snapshot",
    )
    date_hierarchy = "detected_at"
    ordering = ("-detected_at",)
    readonly_fields = tuple(
        field.name for field in MediaPlaybackIncident._meta.fields
    )
    fields = readonly_fields

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(RoyaltyReport)
class RoyaltyReportAdmin(admin.ModelAdmin):
    """Read-only listing of generated royalty reports. Reports are
    generated via /reports/ (or the CLI command); this admin exists so
    a staff user can also see them from the sidebar without visiting
    the frontend page. Downloads still go through the /reports/
    endpoint so the auth check is enforced on the file bytes."""

    list_display = ("period_start", "format", "total_plays", "unique_tracks",
                    "isrc_percent", "generated_at", "generated_by")
    list_filter = ("format",)
    ordering = ("-period_start", "-generated_at")
    readonly_fields = (
        "period_start", "period_end", "format",
        "generated_at", "generated_by",
        "total_plays", "unique_tracks", "unique_artists", "plays_with_isrc",
        "file",
    )
    fields = readonly_fields

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        # Reports can be regenerated from PlayEvent -- allowing delete
        # is safe (no info lost), and useful for tidying test rows.
        return True


class FXCartAdminForm(forms.ModelForm):
    """2.1-B Release D (D6): a new or changed Filepath must be a supported audio
    file inside a permitted media folder (the same boundary the Browse Server
    picker enforces). An unchanged stored path is left exactly as it was."""

    class Meta:
        model = FXCart
        fields = "__all__"

    def clean_filepath(self):
        from library.services.fx_cart_browser import BrowseError, validate_cart_path

        value = self.cleaned_data.get("filepath", "")
        if self.instance.pk and value == self.initial.get("filepath"):
            return value
        try:
            return validate_cart_path(value)
        except BrowseError as exc:
            raise forms.ValidationError(str(exc)) from exc


@admin.register(FXCart)
class FXCartAdmin(admin.ModelAdmin):
    """One-shot cart definitions. Each row becomes a button on both the
    main dashboard and the remote-DJ console, ordered by sort_order.
    File-existence badge in the list view catches "file was deleted
    but the row is still here" mistakes at a glance.

    Change form is customized (admin/library/fxcart/change_form.html) to
    surface a drag-drop upload widget above the standard fields --
    dropped files land under /srv/isadoraair/carts/ via
    /api/fx/cart-upload/ and the JS fills in the filepath input. Hard-
    coded paths (typed into filepath directly) still work; the two
    input methods coexist and neither is destructive to the other."""

    change_form_template = "admin/library/fxcart/change_form.html"
    form = FXCartAdminForm

    def get_urls(self):
        browse = path("browse/", self.admin_site.admin_view(self.browse_view), name="library_fxcart_browse")
        return [browse] + super().get_urls()

    def browse_view(self, request):
        """Read-only directory listing for the Browse Server picker (JSON). Never writes a file."""
        from django.http import JsonResponse
        from library.services import fx_cart_browser as browser

        if not (self.has_change_permission(request) or self.has_add_permission(request)):
            return JsonResponse({"error": "You do not have permission to choose FX Cart files."}, status=403)
        return browser.browse_response(request)

    list_display = ["_badge", "name", "sort_order", "keyboard_shortcut",
                    "retrigger_mode", "gain_db", "enabled"]
    list_editable = ["sort_order", "enabled"]
    list_filter = ["enabled", "retrigger_mode"]
    search_fields = ["name", "filepath"]
    ordering = ["sort_order", "name"]
    fieldsets = [
        (None, {
            "fields": ["name", "filepath", "sort_order", "enabled"],
        }),
        ("Behavior", {
            "fields": ["retrigger_mode", "keyboard_shortcut", "gain_db"],
            "description": (
                "retrigger_mode picks what happens when the button is pressed while "
                "it's already playing (restart is the radio-convention default). "
                "keyboard_shortcut is optional; blank = click-only."
            ),
        }),
        ("Appearance", {
            "fields": ["idle_color", "playing_color"],
            "description": (
                "Button color when idle vs. the fill color that sweeps left-to-right "
                "across the button as the cart plays. RGBA -- pick any color, tune "
                "opacity for softer looks."
            ),
        }),
    ]

    @admin.display(description="")
    def _badge(self, obj):
        if not obj.filepath:
            return format_html('<span title="No file path" style="color:#e67;">&#9888;</span>')
        if not obj.file_exists:
            return format_html(
                '<span title="File not found at {}" style="color:#e67;">&#9888;</span>',
                obj.filepath,
            )
        return format_html('<span title="File OK" style="color:#6c6;">&#9679;</span>')

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        # RGBAColorWidget on both color fields, same as UITheme/CategoryKind.
        if db_field.name in ("idle_color", "playing_color"):
            kwargs["widget"] = RGBAColorWidget
        return super().formfield_for_dbfield(db_field, request, **kwargs)


@admin.register(FXBusConfig)
class FXBusConfigAdmin(admin.ModelAdmin):
    """Singleton config for the FX sub-mixer. Volume + polyphony cap."""

    fieldsets = [
        (None, {
            "fields": ["volume_db", "polyphony_cap"],
            "description": (
                "FX bus output gain into the master mixer plus a cap on simultaneous "
                "fires. Volume takes effect on the next engine command tick (no "
                "restart). Polyphony changes apply to subsequent FX fire admission "
                "decisions without a restart; currently active fires continue."
            ),
        }),
    ]

    def has_add_permission(self, request):
        return not FXBusConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        from django.http import HttpResponseRedirect
        from django.urls import reverse
        obj = FXBusConfig.load()
        return HttpResponseRedirect(
            reverse("admin:library_fxbusconfig_change", args=[obj.pk])
        )

    def save_model(self, request, obj, form, change):
        before = (
            _persisted_singleton_config_snapshot(
                FXBusConfig, obj, _FX_BUS_CONFIG_AUDIT_FIELDS
            )
            if change else None
        )
        super().save_model(request, obj, form, change)
        after = _current_singleton_config_snapshot(
            obj, _FX_BUS_CONFIG_AUDIT_FIELDS
        )
        if (
            before is None
            or before["values"]["volume_db"] != after["values"]["volume_db"]
        ):
            transaction.on_commit(
                lambda: _write_engine_command({"command": "reload_fx_config"})
            )
        _audit_library_singleton_config_change(
            request=request,
            action="update" if change else "create",
            before=before,
            after=after,
            fields=_FX_BUS_CONFIG_AUDIT_FIELDS,
            title="FX bus configuration updated",
            object_type="library.FXBusConfig",
            object_name="FX Bus",
            apply_modes=_FX_BUS_APPLY_MODES,
        )


@admin.register(VoiceTrack)
class VoiceTrackAdmin(admin.ModelAdmin):
    """VT rows -- read-mostly. The create/edit/remove path is the iPortal
    VoiceTrack studio (/voicetracks/studio/, linked from /track/<pk>/ and the
    /voicetracks/ index). Admin visibility here is for one-off inspection;
    admin-side add of a legacy-file row is still allowed.

    2.22B: the ProductionMedia binding is read-only here, and a VoiceTrack is
    NOT deleted from the admin -- "Remove from air" in iPortal is the
    deliberate removal (optimistic revision, audit, confined legacy-file
    cleanup; library.voicetrack_guard). Deleting the parent Track still
    cascades to its VoiceTracks, so the per-object delete permission is left
    as is for the Track admin's cascade check."""

    list_display = ["_badge", "track", "position", "duration_seconds",
                    "recorded_by", "recorded_at", "source"]
    list_filter = ["position", "source"]
    search_fields = ["track__title", "track__artist__name", "filepath"]
    raw_id_fields = ["track"]
    # 2.22B: the ProductionMedia binding is read-only here; it changes only
    # through the locked binding service (iPortal / library.services.voicetrack_media).
    readonly_fields = ["duration_seconds", "recorded_at", "edited_at", "media"]
    ordering = ["-recorded_at"]

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def change_view(self, request, object_id, form_url="", extra_context=None):
        return super().change_view(request, object_id, form_url,
                                   extra_context={**(extra_context or {}), "show_delete": False})

    def delete_view(self, request, object_id, extra_context=None):
        raise PermissionDenied("Voice tracks are removed in iPortal (Remove from air), not in the admin.")

    def delete_model(self, request, obj):
        raise PermissionDenied("Voice tracks are removed in iPortal (Remove from air), not in the admin.")

    def delete_queryset(self, request, queryset):
        raise PermissionDenied("Voice tracks are removed in iPortal (Remove from air), not in the admin.")

    @admin.display(description="")
    def _badge(self, obj):
        if obj.media_id is not None:
            if obj.file_exists:
                return format_html('<span title="iPortal take (ProductionMedia)" style="color:#6c6;">&#9679;</span>')
            return format_html('<span title="Bound take not playable" style="color:#e67;">&#9888;</span>')
        if not obj.filepath:
            return format_html('<span title="No file path" style="color:#e67;">&#9888;</span>')
        if not obj.file_exists:
            return format_html(
                '<span title="File not found at {}" style="color:#e67;">&#9888;</span>',
                obj.filepath,
            )
        return format_html('<span title="File OK" style="color:#6c6;">&#9679;</span>')


class TransportRangeInput(forms.NumberInput):
    input_type = "range"


class PlayoutTransportConfigForm(forms.ModelForm):
    recover_owning_session = forms.BooleanField(
        label="Recover Auto after owning Remote DJ session terminates",
        initial=True, disabled=True, required=False,
    )

    class Meta:
        model = PlayoutTransportConfig
        fields = "__all__"
        labels = {"start_next_fade_ms": "Start Next / Fade to Stop duration (ms)"}
        help_texts = {"start_next_fade_ms": "Shared fade duration, from 250 to 10,000 milliseconds."}
        widgets = {
            "fade_stop_silence_timeout_s": TransportRangeInput(attrs={
                "min": fade_to_stop_policy.TIMEOUT_MIN, "max": fade_to_stop_policy.TIMEOUT_MAX,
                "step": fade_to_stop_policy.TIMEOUT_STEP,
            }),
            "fade_stop_silence_threshold_dbfs": TransportRangeInput(attrs={
                "min": fade_to_stop_policy.THRESHOLD_MIN, "max": fade_to_stop_policy.THRESHOLD_MAX, "step": 1,
            }),
        }


@admin.register(PlayoutTransportConfig)
class PlayoutTransportConfigAdmin(admin.ModelAdmin):
    """Singleton (Config > Playout Transport Config). Roadmap 2.23 D1/D8."""

    form = PlayoutTransportConfigForm
    change_form_template = "admin/library/playouttransportconfig/change_form.html"
    fieldsets = [
        (None, {
            "fields": ["start_next_fade_ms", "start_next_releases_manual"],
            "description": (
                "Start Next fades the outgoing deck on its own mixer input (the "
                "microphone, FX, Voice Track and program gains are never touched) "
                "and starts the next item so its cue-in lands at the end of the "
                "fade. Fade to Stop fades the playing decks and holds the next "
                "scheduled item in Manual. The shared duration and Manual release "
                "setting apply to the next Start Next press."
            ),
        }),
        ("Fade to Stop recovery", {
            "fields": ["recover_owning_session", "fade_stop_silence_enabled",
                       "fade_stop_silence_timeout_s", "fade_stop_silence_threshold_dbfs"],
            "description": "Changes apply to the next Fade to Stop press. An existing hold keeps its accepted settings.",
        }),
    ]

    def has_add_permission(self, request):
        return not PlayoutTransportConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        from django.http import HttpResponseRedirect
        from django.urls import reverse
        obj = PlayoutTransportConfig.load()
        return HttpResponseRedirect(
            reverse("admin:library_playouttransportconfig_change", args=[obj.pk])
        )

    def save_model(self, request, obj, form, change):
        before = (
            _persisted_singleton_config_snapshot(
                PlayoutTransportConfig, obj, _PLAYOUT_TRANSPORT_CONFIG_AUDIT_FIELDS
            )
            if change else None
        )
        super().save_model(request, obj, form, change)
        _audit_library_singleton_config_change(
            request=request,
            action="update" if change else "create",
            before=before,
            after=_current_singleton_config_snapshot(
                obj, _PLAYOUT_TRANSPORT_CONFIG_AUDIT_FIELDS
            ),
            fields=_PLAYOUT_TRANSPORT_CONFIG_AUDIT_FIELDS,
            title="Playout transport configuration updated",
            object_type="library.PlayoutTransportConfig",
            object_name="Playout Transport Config",
            apply_modes=_PLAYOUT_TRANSPORT_APPLY_MODES,
        )


@admin.register(VoiceTrackConfig)
class VoiceTrackConfigAdmin(admin.ModelAdmin):
    """Singleton (Config > Voice Track Config). Applies to every VT
    airing; per-VT overrides can be added later if a specific song
    needs a different duck depth."""

    fieldsets = [
        (None, {
            "fields": ["program_duck_db", "duck_ramp_ms", "min_gap_ms"],
            "description": (
                "Duck depth is the dB attenuation applied to the deck-mixer "
                "(music) bus while a VT is playing. -6 dB is a comfortable "
                "default for hearing the VT over most master-limited mixes; "
                "increase (more negative) for a starker duck, 0 for no duck."
            ),
        }),
    ]

    def has_add_permission(self, request):
        return not VoiceTrackConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        from django.http import HttpResponseRedirect
        from django.urls import reverse
        obj = VoiceTrackConfig.load()
        return HttpResponseRedirect(
            reverse("admin:library_voicetrackconfig_change", args=[obj.pk])
        )

    def save_model(self, request, obj, form, change):
        before = (
            _persisted_singleton_config_snapshot(
                VoiceTrackConfig, obj, _VOICE_TRACK_CONFIG_AUDIT_FIELDS
            )
            if change else None
        )
        super().save_model(request, obj, form, change)
        _audit_library_singleton_config_change(
            request=request,
            action="update" if change else "create",
            before=before,
            after=_current_singleton_config_snapshot(
                obj, _VOICE_TRACK_CONFIG_AUDIT_FIELDS
            ),
            fields=_VOICE_TRACK_CONFIG_AUDIT_FIELDS,
            title="Voice track configuration updated",
            object_type="library.VoiceTrackConfig",
            object_name="Voice Track Config",
            apply_modes=_VOICE_TRACK_APPLY_MODES,
        )
