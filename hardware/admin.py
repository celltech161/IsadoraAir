import hashlib
import json
import re

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect
from django.urls import reverse

from .devices import (
    ACCESS_UNKNOWN,
    READ_ONLY,
    WRITABLE,
    list_alsa_card_identities,
    list_input_devices,
    list_mixer_controls,
    list_output_devices,
    mixer_card_identity,
    mixer_value,
    set_mixer_control,
)
from . import rates
from .models import AudioInput, AudioOutput, AudioPipeline, DuckingConfig, RemoteDJAudioInput
from monitoring.models import emit_event
from library.services import engine_restart_safety
from monitoring.services.config_audit import emit_config_change_event
from updatecenter.backend_client import BackendError, UpdaterClient

# Must match engine.py's STUDIO_MONITOR_NAME.
STUDIO_MONITOR_NAME = "Studio Monitor"

_GAP_SETTINGS = ("audio_gap_history_minutes", "audio_gap_memory_limit_mb", "audio_gap_auto_capture_enabled",
                 "audio_gap_capture_storage_mb")
_PIPELINE_AUDIT_FIELDS = (
    "sample_rate",
    "program_gain_db",
    "audio_gap_diagnostics_enabled",
    *_GAP_SETTINGS,
    "ducking_enabled",
    "duck_level_db",
    "ptt_auto_manual_enabled",
    "remote_dj_gain_db",
)
_PIPELINE_APPLY_MODES = {
    "sample_rate": "engine_restart_required",
    "program_gain_db": "engine_restart_required",
    "audio_gap_diagnostics_enabled": "engine_and_encoders_restart_required",
    "audio_gap_history_minutes": "next_engine_start",
    "audio_gap_memory_limit_mb": "next_engine_start",
    "audio_gap_auto_capture_enabled": "on_at_next_engine_start_off_at_once",
    "audio_gap_capture_storage_mb": "immediate",
    "ducking_enabled": "next_ptt_transition",
    "duck_level_db": "next_ptt_transition",
    "ptt_auto_manual_enabled": "next_ptt_transition",
    "remote_dj_gain_db": "next_remote_dj_session",
}

# The Audio Pipeline fields whose save restarts the engine (see save_model).
_RESTART_PIPELINE_FIELDS = frozenset({"sample_rate", "program_gain_db"})


def _pipeline_restart_target(restart_fields):
    return {"unit": "isadoraair-engine.service", "changed_fields": sorted(restart_fields)}
_AUDIO_INPUT_AUDIT_FIELDS = (
    "name",
    "device",
    "device_identity_kind",
    "device_identity",
    "gain_db",
)
_AUDIO_OUTPUT_AUDIT_FIELDS = (
    "name",
    "device",
    "device_identity_kind",
    "device_identity",
)
_STUDIO_MONITOR_AGC_AUDIT_FIELDS = (
    "agc_enabled",
    "agc_ratio",
    "agc_threshold",
    "agc_soft_knee",
    "agc_makeup_gain_db",
)
_SAFE_MIXER_VALUE_TYPES = (bool, int, float, str, type(None))


def _persisted_audio_snapshot(model, obj, fields):
    """Read the exact pre-save values for one explicitly audited model."""

    if not getattr(obj, "pk", None):
        return None
    row = model.objects.filter(pk=obj.pk).values(
        "pk", *fields, "mixer_control_values"
    ).first()
    return dict(row) if row is not None else None


def _current_audio_snapshot(obj, fields):
    snapshot = {"pk": obj.pk}
    snapshot.update({field: getattr(obj, field) for field in fields})
    snapshot["mixer_control_values"] = dict(obj.mixer_control_values or {})
    return snapshot


def _safe_audio_changes(before, after, fields):
    """Return compact safe scalar and per-control mixer differences."""

    changed_fields = []
    changes = {}
    redacted_fields = []
    for field in fields:
        old = before.get(field) if before is not None else None
        new = after.get(field) if after is not None else None
        if before is not None and after is not None and old == new:
            continue
        changed_fields.append(field)
        changes[field] = {"old": old, "new": new}

    old_mixer = (before or {}).get("mixer_control_values") or {}
    new_mixer = (after or {}).get("mixer_control_values") or {}
    for control_id in sorted(set(old_mixer) | set(new_mixer)):
        old = old_mixer.get(control_id)
        new = new_mixer.get(control_id)
        if before is not None and after is not None and old == new:
            continue
        field = f"mixer_control_values.{control_id}"
        changed_fields.append(field)
        if isinstance(old, _SAFE_MIXER_VALUE_TYPES) and isinstance(
            new, _SAFE_MIXER_VALUE_TYPES
        ):
            changes[field] = {"old": old, "new": new}
        else:
            # Admin-generated controls are scalar.  If legacy/corrupt JSON is
            # unexpectedly structured, retain the field name but never dump it.
            redacted_fields.append(field)
    return changed_fields, changes, redacted_fields


def _input_apply_modes(action, changed_fields):
    return {
        field: (
            "no_hardware_reversal_on_delete"
            if action == "delete" and field.startswith("mixer_control_values.")
            else "immediate_hardware_apply_attempted"
            if field.startswith("mixer_control_values.")
            else "engine_restart_required"
        )
        for field in changed_fields
    }


def _output_apply_modes(action, before, after, changed_fields):
    old_name = (before or {}).get("name")
    new_name = (after or {}).get("name")
    studio_monitor = STUDIO_MONITOR_NAME in {old_name, new_name}
    modes = {}
    for field in changed_fields:
        if field.startswith("mixer_control_values."):
            modes[field] = (
                "no_hardware_reversal_on_delete"
                if action == "delete"
                else "immediate_hardware_apply_attempted"
            )
        elif action == "delete" or field == "name":
            modes[field] = "engine_restart_required"
        elif field == "device":
            modes[field] = (
                "live_output_reload_requested"
                if studio_monitor
                else "engine_restart_required"
            )
        elif field in {"device_identity_kind", "device_identity"}:
            modes[field] = "live_recovery_config_refresh_requested"
        elif field in _STUDIO_MONITOR_AGC_AUDIT_FIELDS:
            modes[field] = "live_output_reload_requested"
        else:
            modes[field] = "configuration_persisted"
    return modes


def _audit_audio_device_change(*, request, action, object_type, before, after):
    """Emit one explicit Admin-transaction audit for an input or output."""

    is_input = object_type == "hardware.AudioInput"
    fields = _AUDIO_INPUT_AUDIT_FIELDS if is_input else _AUDIO_OUTPUT_AUDIT_FIELDS
    names = {(before or {}).get("name"), (after or {}).get("name")}
    if not is_input and STUDIO_MONITOR_NAME in names:
        fields += _STUDIO_MONITOR_AGC_AUDIT_FIELDS
    changed_fields, changes, redacted = _safe_audio_changes(before, after, fields)
    if not changed_fields:
        return

    if is_input:
        apply_modes = _input_apply_modes(action, changed_fields)
        restart_required = any(
            not field.startswith("mixer_control_values.")
            for field in changed_fields
        )
        label = "Audio input"
    else:
        apply_modes = _output_apply_modes(action, before, after, changed_fields)
        restart_required = any(
            mode == "engine_restart_required" for mode in apply_modes.values()
        )
        label = "Audio output"

    identity = after if after is not None else before
    emit_config_change_event(
        category="hardware",
        title=f"{label} configuration {action}d",
        action=action,
        object_type=object_type,
        object_id=(identity or {}).get("pk"),
        object_name=(identity or {}).get("name"),
        changed_fields=changed_fields,
        changes=changes,
        redacted_fields=redacted,
        request=request,
        apply_modes=apply_modes,
        restart_required=restart_required,
    )


def _audio_snapshot_fields(model):
    if model is AudioInput:
        return _AUDIO_INPUT_AUDIT_FIELDS
    return _AUDIO_OUTPUT_AUDIT_FIELDS + _STUDIO_MONITOR_AGC_AUDIT_FIELDS


def _alsa_store(request=None):
    """Snapshot the kernel's live ALSA mixer state to
    /var/lib/alsa/asound.state so a reboot restores it via the
    stock `alsa-restore.service` (static, pulled in by sound.target
    on any box with sound cards). Without this call, admin edits go
    to the LIVE kernel state via `amixer sset` but are lost on any
    hard power cut -- the persistent snapshot only updates on
    `alsa-restore.service` ExecStop, i.e. clean shutdown. Runs once
    per save (snapshot covers ALL cards, so per-control calls would
    be wasted). Failure is logged but non-fatal -- the live state is
    already correct; only the reboot survivability is at risk."""
    try:
        result = UpdaterClient().store_alsa_state()
        if result.get("state") in {"accepted", "running"}:
            operation_id = str(result.get("operation_id", ""))[:36]
            if request is not None:
                messages.warning(
                    request,
                    f"ALSA persistence was accepted but is still pending (operation {operation_id}).",
                )
            emit_event(
                category="hardware", level="warning",
                title="ALSA persistence remains pending in protected broker",
                detail={"operation_id": operation_id},
                dedupe_key="hardware|alsactl_store_pending",
            )
    except BackendError as exc:
        stderr = str(exc)
        if request is not None:
            messages.warning(
                request,
                f"alsactl store failed -- live changes applied, but a reboot will "
                f"revert them. See /monitoring/ Recent Events for detail. ({stderr[:120]})",
            )
        emit_event(
            category="hardware",
            level="warning",
            title="alsactl store failed after mixer save (reboot persistence at risk)",
            detail={"error": stderr[:500]},
            dedupe_key="hardware|alsactl_store_failed",
        )

_CARD_RE = re.compile(r"plughw:(\d+),")


def _parse_card_number(device):
    m = _CARD_RE.match(device or "")
    return int(m.group(1)) if m else None


def _effective_mixer_target(kind, identity, device):
    """Return the configured device identity that owns rendered controls."""

    if kind == "alsa_card_id" and identity:
        return ("alsa_card_id", identity)
    return ("raw", device or "")


def _mixer_target_changed(form):
    """Whether a bound form moved away from the target it was rendered for.

    Django builds the synthetic ``mixer_*`` fields before binding submitted
    model values, so their control IDs always belong to the effective target
    in ``form.initial``. Do not compare against ``form.instance`` here: by
    ``save_model`` time it already contains the submitted identity/device.
    """

    initial = getattr(form, "initial", None)
    cleaned = getattr(form, "cleaned_data", None)
    target_fields = ("device_identity_kind", "device_identity", "device")
    if not isinstance(initial, dict) or not isinstance(cleaned, dict):
        return False
    if not all(field in initial for field in target_fields):
        return False

    before = _effective_mixer_target(
        initial["device_identity_kind"],
        initial["device_identity"],
        initial["device"],
    )
    after = _effective_mixer_target(
        cleaned.get("device_identity_kind", initial["device_identity_kind"]),
        cleaned.get("device_identity", initial["device_identity"]),
        cleaned.get("device", initial["device"]),
    )
    return before != after


def _effective_mixer_card_number(obj, direction):
    """Resolve the numeric card whose controls affect the effective device.

    Stable identity takes precedence over ``device`` in the engine, so the
    admin must use the same precedence. The raw numeric path is fallback-only
    while ``alsa_card_id`` is active and must not receive mixer changes. If the
    configured identity is currently unavailable, expose no controls rather
    than silently operating on the fallback card.
    """

    if not obj:
        return None
    if obj.device_identity_kind == "alsa_card_id" and obj.device_identity:
        try:
            identities = list_alsa_card_identities(direction)
        except Exception:
            return None
        return next(
            (
                identity.card_index
                for identity in identities
                if identity.card_id == obj.device_identity
            ),
            None,
        )
    return _parse_card_number(obj.device)


def _mixer_controls_for(obj, role):
    direction = "playback" if role == "output" else "capture"
    card = _effective_mixer_card_number(obj, direction)
    return list_mixer_controls(card) if card is not None else []


# ALSA controls whose name matches this pattern are OUTPUT-side (playback,
# monitoring, digital-out). Everything else on the same card is treated as
# INPUT-side (capture/mic/line-in). Purpose: card 2 exposes BOTH the mic
# and the studio-monitor via one physical device -- without this split
# both admin pages would show every control on the card, and it wasn't
# clear which page was the right place to change e.g. Master. Fall-through
# to INPUT for anything unmatched preserves the pre-split behavior for
# controls with exotic names on cards we haven't seen yet.
_OUTPUT_CONTROL_RE = re.compile(
    r"^(Master|Headphone|Speaker|PCM|Front|Surround|Center|LFE|Side|Digital|IEC958|Beep|Line Boost)\b",
    re.IGNORECASE,
)


def _mixer_page(obj, role):
    """(this page's controls, the signature of the card they were read from)"""
    controls = _mixer_controls_for(obj, role)
    card = _effective_mixer_card_number(obj, "playback" if role == "output" else "capture") if controls else None
    signature = _mixer_signature(card, controls)
    if not signature:                                    # a card that cannot be told from another one is only shown
        controls = [{**control, "access": ACCESS_UNKNOWN} for control in controls]
    return [c for c in controls if _mixer_role(c) == role], signature


def _mixer_role(control):
    if control.get("separate"):     # one name for both directions: each half belongs where its direction does
        return "output" if control["direction"] == "playback" else "input"
    return "output" if _OUTPUT_CONTROL_RE.match(control["label"]) else "input"


def _mixer_controls_for_role(obj, role):
    """Card mixer controls filtered to one role (input/output). Preserves
    the source ordering from `amixer controls` so field indices stay
    stable across renders."""
    return [c for c in _mixer_controls_for(obj, role) if _mixer_role(c) == role]


_MIXER_SIGNATURE = "mixer_signature"


def _mixer_field_names(controls):
    return [f"mixer_{i}" for i in range(len(controls))] + [_MIXER_SIGNATURE]


def _mixer_signature(card, controls):
    """Which card and which controls, in order and with what can be done to them, a page was made for; empty if the card cannot be
    identified. ``mixer_3`` means nothing without it: after a USB card came back under another number, the same field would set a
    control of another card."""
    identity = mixer_card_identity(card) if card is not None else None
    if identity is None:
        return ""
    what = [identity, [[c["control_id"], c["has_enum"], c["has_volume"], c["direction"], c["separate"], c["access"], c["enum_items"]] for c in controls]]
    return hashlib.sha256(json.dumps(what).encode()).hexdigest()[:32]


def _mixer_changes_left_out(form, control_map):
    """Whether the operator changed a control on a page whose card or controls are not (confirmed to be) the same any more, so that
    the form, which is made again from the card on its way in, does not take the change."""
    data = getattr(form, "data", None) or {}

    def plain(value):
        return {None: "", "False": "", "True": "on"}.get(value, str(value))
    return any(plain(data.get(name)) != plain(data.get(f"initial-{name}"))
               for name in (key.removeprefix("initial-") for key in data if key.startswith("initial-mixer_"))
               if name not in control_map or control_map[name]["access"] != WRITABLE)


def _inject_mixer_form_fields(form, controls, signature=""):
    """Add one form field per control (ChoiceField/BooleanField/IntegerField depending on control kind), showing the value the
    sound card has now. Returns a mapping field_name -> control dict for the save-side path to reuse.

    The stored values are what was last applied from this page, not what the card has: showing those hid a change the card had
    refused. Each field carries the value it was shown with (``show_hidden_initial``), so a save acts on what the operator
    changed and on nothing else."""
    control_map = {}
    for idx, control in enumerate(controls):
        field_name = f"mixer_{idx}"
        initial = mixer_value(control)
        common = {"label": control["label"] + (" (%)" if control["has_volume"] else ""), "required": False,
                  "disabled": control["access"] != WRITABLE, "show_hidden_initial": control["access"] == WRITABLE}
        if control["access"] != WRITABLE:
            common["help_text"] = ("Reported by the sound card; it cannot be changed." if control["access"] == READ_ONLY else
                                   "Shown only: it could not be confirmed that it can be changed.")
        if control["has_enum"]:
            choices = [(item, item) for item in control["enum_items"]]
            if initial not in control["enum_items"]:
                choices.insert(0, ("", "—"))
                initial = ""
            field = forms.ChoiceField(choices=choices, initial=initial, **common)
        elif control["has_volume"]:
            field = forms.IntegerField(initial=initial, min_value=0, max_value=100, **common)
        else:
            field = forms.BooleanField(initial=bool(initial), **common)
        form.base_fields[field_name] = field
        control_map[field_name] = control
    if control_map:
        form.base_fields[_MIXER_SIGNATURE] = forms.CharField(required=False, initial=signature, widget=forms.HiddenInput)
    return control_map


def _apply_mixer_form_changes(request, obj, form, card):
    """Apply the mixer fields the operator changed, and store what the sound card then really holds.

    A control the card refuses, or that reads back differently, is reported by name and not stored, so the next save can try it
    again. Controls that were not changed are neither written nor stored. The live ALSA state is snapshotted once if anything
    was applied, so a reboot survives."""
    control_map = getattr(form, "_mixer_control_map", {})
    wanted = {}
    for field_name in getattr(form, "changed_data", control_map):
        control = control_map.get(field_name)
        value = form.cleaned_data.get(field_name)
        if control and control["access"] == WRITABLE and value is not None and value != "":
            wanted[field_name] = (control, value)
    if _mixer_changes_left_out(form, control_map):
        messages.error(request, "The sound card or its controls could not be confirmed to be the ones this page was made for. Its mixer "
                                "controls were not changed; open the page again.")
        return
    if not wanted:
        return
    live = list_mixer_controls(card) if card is not None else []
    if not live:
        messages.error(request, "The sound card cannot be reached. Its mixer controls were not changed; save again when it is back.")
        return
    identity, signature = mixer_card_identity(card), _mixer_signature(card, live)
    if not signature or form.cleaned_data.get(_MIXER_SIGNATURE) != signature:
        messages.error(request, "The sound card or its controls are not the ones this page was made for. Its mixer controls were "
                                "not changed; open the page again.")
        return
    live = {control["control_id"]: control for control in live}
    values = dict(obj.mixer_control_values or {})
    applied, failures = False, []
    for control, value in wanted.values():
        control_id, now = control["control_id"], live.get(control["control_id"])
        if now is None:
            failures.append((control["label"], "the sound card no longer has this control"))
            continue
        if mixer_value(now) == value:
            values[control_id] = value          # the card has it already
            continue
        result = set_mixer_control(card, now, value) if mixer_card_identity(card) == identity else None
        if result is None or mixer_card_identity(card) != identity:        # what was read back may be the other card's
            failures.append((control["label"], "another sound card may have taken this one's place; the controls after it were not tried"))
            break
        if result.applied:
            applied, values[control_id] = True, result.value
            if result.value != value:
                messages.info(request, f"'{control['label']}' is at {result.value}%, the sound card's nearest step to {value}%.")
        else:
            failures.append((control["label"], result.problem))
            if not result.reachable:
                failures[-1] = (control["label"], result.problem + "; the controls after it were not tried")
                break
    for label, problem in failures:
        messages.error(request, f"'{label}' was not changed: {problem}.")
    if failures:
        emit_event(category="hardware", level="warning", title="Sound card did not take a mixer change",
                   detail={"device": str(obj), "controls": [{"control": label, "problem": problem} for label, problem in failures[:20]]},
                   dedupe_key=f"hardware|mixer_refused|{obj._meta.model_name}|{obj.pk}")
    if values != (obj.mixer_control_values or {}):
        obj.mixer_control_values = values
        obj.save(update_fields=["mixer_control_values"])
    if applied:
        _alsa_store(request=request)


def _apply_mixer_form_changes_for_effective_target(request, obj, form, direction):
    """Apply controls only when they still belong to the submitted target."""

    if _mixer_target_changed(form):
        if request is not None:
            messages.warning(
                request,
                "Audio device changed. Hardware mixer controls were not applied "
                "because the controls shown belonged to the previous device. "
                "Reopen this page to configure the newly selected device.",
            )
        return
    _apply_mixer_form_changes(
        request,
        obj,
        form,
        _effective_mixer_card_number(obj, direction),
    )


def retired_rate_warning(rate):
    return (f"This station is configured for {rates.label(rate)}, which IsadoraAir no longer "
            "supports. It stays in use until an administrator selects 44.1 kHz or 48 kHz.")


class AudioPipelineForm(forms.ModelForm):
    """Combined form: edits AudioPipeline's own fields plus DuckingConfig
    and RemoteDJAudioInput on one page. Those two are tiny singletons
    (1-2 fields each) whose separate admin listings were more UI noise
    than clarity -- consolidating them here means "all pipeline-wide
    audio config in one place". The extra fields load from and save
    back to their own singleton rows.

    Restart discipline (see save_model): sample_rate and program_gain_db
    trigger an engine restart because both are baked into pipeline topology.
    The audio-gap gate is saved only and needs a later coordinated Engine +
    encoder restart. Ducking is re-read by
    the engine on every PTT toggle (per DuckingConfig's docstring);
    Remote DJ gain is re-read at session start (per
    RemoteDJAudioInput's docstring). Editing only those on this page
    should not disrupt on-air audio."""

    ducking_enabled = forms.BooleanField(
        required=False,
        label="Ducking enabled",
        help_text="Off = program audio is unaffected by mic PTT. On = program "
                  "audio is attenuated to the level below whenever ANY mic (studio "
                  "or remote) is live.",
    )
    duck_level_db = forms.FloatField(
        label="Duck level (dB)",
        help_text="How much to attenuate deck/program audio while a mic is live, "
                  "in dB. Negative = quieter (-12 = roughly quarter volume). Ramped "
                  "over ~500ms on PTT toggle. Takes effect on the NEXT toggle.",
    )
    ptt_auto_manual_enabled = forms.BooleanField(
        required=False,
        label="PTT automatically holds Manual mode",
        help_text="When enabled, taking either the Studio Mic or Remote DJ mic "
                  "live automatically changes Auto to Manual and restores Auto "
                  "when the final mic releases, but only if PTT caused Manual "
                  "mode. When disabled, PTT never changes Auto/Manual mode; "
                  "select Manual explicitly when desired.",
    )
    remote_dj_gain_db = forms.FloatField(
        label="Remote DJ mic gain (dB)",
        help_text="Software gain applied to the incoming remote-DJ mic before it "
                  "joins the on-air mix. Default +6 dB compensates for browser "
                  "WebRTC's typical lower output level. Takes effect on the NEXT "
                  "Remote DJ connect.",
    )

    # Roadmap 1.20 (revised): explicit, per-save, superuser-only override of the
    # engine restart safeguard. Never persisted; never a model field.
    engine_restart_override = forms.BooleanField(
        required=False,
        label="Override the engine restart safeguard (superuser)",
        help_text="Only needed when this save restarts the engine while a microphone "
                  "or Remote DJ connection is live, or the engine status is "
                  "unavailable. Applies to this save only.",
    )
    engine_restart_override_reason = forms.CharField(
        required=False, max_length=engine_restart_safety.OVERRIDE_REASON_MAX_LENGTH,
        label="Override reason",
        help_text="Required with the override; recorded in the audit trail.",
    )

    class Meta:
        model = AudioPipeline
        fields = [
            "sample_rate", "program_gain_db", "vu_meter_min_db",
            "audio_gap_diagnostics_enabled", "audio_gap_history_minutes", "audio_gap_memory_limit_mb",
            "audio_gap_auto_capture_enabled", "audio_gap_capture_storage_mb",
        ]

    # Set by AudioPipelineAdmin.get_form so clean() can see the acting user.
    request = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # A row may hold a rate retired in r0155. Offer it, labelled, so the page
        # shows the real current rate and an unrelated save keeps it; any change
        # must be to a supported rate (the field's choices refuse anything else).
        stored = self.instance.sample_rate if self.instance.pk else None
        self.retired_sample_rate = None if stored is None or rates.is_supported(stored) else stored
        if self.retired_sample_rate is not None:
            field = self.fields["sample_rate"]
            field.choices = [(stored, f"{rates.label(stored)} (unsupported, select 44.1 or 48 kHz)"),
                             *rates.SAMPLE_RATE_CHOICES]
            field.help_text = f"{retired_rate_warning(stored)} {rates.SAMPLE_RATE_HELP}"
        ducking = DuckingConfig.load()
        self.fields["ducking_enabled"].initial = ducking.enabled
        self.fields["duck_level_db"].initial = ducking.duck_level_db
        self.fields["ptt_auto_manual_enabled"].initial = ducking.ptt_auto_manual_enabled
        self.fields["remote_dj_gain_db"].initial = RemoteDJAudioInput.load().gain_db

    def _get_validation_exclusions(self):
        exclude = super()._get_validation_exclusions()
        # The model's choices no longer include a retired rate; keeping it
        # unchanged is allowed, choosing it is not (see __init__).
        if (self.retired_sample_rate is not None
                and self.cleaned_data.get("sample_rate") == self.retired_sample_rate):
            exclude.add("sample_rate")
        return exclude

    def clean(self):
        cleaned = super().clean()
        # Reject a blocked restart-triggering save BEFORE any configuration is
        # written. save_model() repeats this decision with a fresh assessment
        # immediately before writing, so a state change between validation and
        # save is still refused.
        restarting = _RESTART_PIPELINE_FIELDS & set(self.changed_data)
        if restarting and not self.errors:
            admission = engine_restart_safety.admit_engine_restart(
                getattr(self.request, "user", None), entry_point="audio_pipeline",
                target=_pipeline_restart_target(restarting),
                override_requested=bool(cleaned.get("engine_restart_override")),
                reason=cleaned.get("engine_restart_override_reason", ""),
                # An authorized override is recorded once, by save_model.
                audit_override=False,
            )
            if not admission.allowed:
                raise forms.ValidationError(admission.message)
        return cleaned


@admin.register(AudioPipeline)
class AudioPipelineAdmin(admin.ModelAdmin):
    form = AudioPipelineForm
    fieldsets = (
        ("Pipeline", {
            "fields": ("sample_rate", "program_gain_db", "vu_meter_min_db"),
            "description": (
                "IsadoraAir supports station rates of 44.1 and 48 kHz. "
                "sample_rate and program_gain_db are baked into the pipeline at "
                "build time -- changing either triggers an engine restart on "
                "save (brief on-air silence). vu_meter_min_db is client-side "
                "only and takes effect on next dashboard reload; no restart."
            ),
        }),
        ("Diagnostics", {
            "fields": ("audio_gap_diagnostics_enabled", ("audio_gap_history_minutes", "audio_gap_memory_limit_mb"),
                       "audio_gap_auto_capture_enabled", "audio_gap_capture_storage_mb"),
            "description": (
                "Checked enables the bounded audio-artifact transport diagnostics; "
                "unchecked disables all active diagnostic sampling, callbacks, and "
                "writes. This is saved as the desired startup state. Restart "
                "isadoraair-engine and isadoraair-encoders for a change to take "
                "effect; saving this page does not restart either service and "
                "StereoTool does not need a restart. Captures are made and managed on "
                "the Monitoring page."
            ),
        }),
        ("PTT / Automation Mode", {
            "fields": ("ptt_auto_manual_enabled",),
            "description": "Read fresh by the engine on each PTT/mic transition -- no restart needed.",
        }),
        ("Ducking (mic on-air)", {
            "fields": ("ducking_enabled", "duck_level_db"),
            "description": "Read fresh by the engine on each PTT toggle -- no restart needed.",
        }),
        ("Engine restart safeguard", {
            "fields": ("engine_restart_override", "engine_restart_override_reason"),
            "description": (
                "Saving a changed sample rate or program gain restarts the engine. "
                "That is refused while a microphone or Remote DJ connection is "
                "live, or while the engine status is unavailable or stale. Only a "
                "superuser may override, for this save only, with a written reason."
            ),
        }),
        ("Remote DJ mic input", {
            "fields": ("remote_dj_gain_db",),
            "description": "Read at session start -- takes effect on the next Remote DJ connect. No restart needed.",
        }),
    )

    class Media:
        js = ["hardware/js/audio_pipeline_confirm.js"]

    def get_form(self, request, obj=None, **kwargs):
        form_class = super().get_form(request, obj, **kwargs)
        # Bind the acting request so clean() can apply the restart safeguard
        # (and the superuser-only override) before anything is saved.
        return type(form_class.__name__, (form_class,), {"request": request})

    def render_change_form(self, request, context, *args, **kwargs):
        # The form knows the stored rate; a refused POST has already applied the
        # submitted value to the instance.
        retired = getattr(getattr(context.get("adminform"), "form", None), "retired_sample_rate", None)
        if retired is not None:
            messages.warning(request, retired_rate_warning(retired))
        return super().render_change_form(request, context, *args, **kwargs)

    def has_add_permission(self, request):
        return not AudioPipeline.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj = AudioPipeline.load()
        return HttpResponseRedirect(
            reverse("admin:hardware_audiopipeline_change", args=[obj.pk])
        )

    def save_model(self, request, obj, form, change):
        # Roadmap 1.20 (revised): the authoritative restart-safeguard decision,
        # made with a FRESH assessment before any configuration is written, so a
        # blocked save modifies nothing even if the engine state changed after
        # form validation.
        restart_fields = _RESTART_PIPELINE_FIELDS & set(form.changed_data)
        admission = None
        restart_target = _pipeline_restart_target(restart_fields)
        if restart_fields:
            admission = engine_restart_safety.admit_engine_restart(
                getattr(request, "user", None), entry_point="audio_pipeline",
                target=restart_target,
                override_requested=bool(form.cleaned_data.get("engine_restart_override")),
                reason=form.cleaned_data.get("engine_restart_override_reason", ""),
            )
            if not admission.allowed:
                if request is not None:
                    messages.error(request, admission.message)
                raise PermissionDenied(admission.message)
        old_pipeline = AudioPipeline.objects.filter(pk=obj.pk).values(
            "sample_rate", "program_gain_db", "audio_gap_diagnostics_enabled", *_GAP_SETTINGS
        ).first() if obj.pk else None
        old_ducking = DuckingConfig.objects.filter(pk=1).values(
            "enabled", "duck_level_db", "ptt_auto_manual_enabled"
        ).first()
        old_remote = RemoteDJAudioInput.objects.filter(pk=1).values("gain_db").first()
        before = None
        if old_pipeline is not None:
            before = {
                "sample_rate": old_pipeline["sample_rate"],
                "program_gain_db": old_pipeline["program_gain_db"],
                "audio_gap_diagnostics_enabled": old_pipeline[
                    "audio_gap_diagnostics_enabled"],
                **{field: old_pipeline[field] for field in _GAP_SETTINGS},
                "ducking_enabled": (
                    old_ducking["enabled"]
                    if old_ducking is not None
                    else DuckingConfig._meta.get_field("enabled").get_default()
                ),
                "duck_level_db": (
                    old_ducking["duck_level_db"]
                    if old_ducking is not None
                    else DuckingConfig._meta.get_field("duck_level_db").get_default()
                ),
                "ptt_auto_manual_enabled": (
                    old_ducking["ptt_auto_manual_enabled"]
                    if old_ducking is not None
                    else DuckingConfig._meta.get_field("ptt_auto_manual_enabled").get_default()
                ),
                "remote_dj_gain_db": (
                    old_remote["gain_db"]
                    if old_remote is not None
                    else RemoteDJAudioInput._meta.get_field("gain_db").get_default()
                ),
            }

        super().save_model(request, obj, form, change)
        # Fold the extra fields onto their own singletons.
        ducking = DuckingConfig.load()
        ducking.enabled = form.cleaned_data["ducking_enabled"]
        ducking.duck_level_db = form.cleaned_data["duck_level_db"]
        ducking.ptt_auto_manual_enabled = form.cleaned_data["ptt_auto_manual_enabled"]
        ducking.save()
        rdj = RemoteDJAudioInput.load()
        rdj.gain_db = form.cleaned_data["remote_dj_gain_db"]
        rdj.save()

        after = {
            "sample_rate": obj.sample_rate,
            "program_gain_db": obj.program_gain_db,
            "audio_gap_diagnostics_enabled": obj.audio_gap_diagnostics_enabled,
            **{field: getattr(obj, field) for field in _GAP_SETTINGS},
            "ducking_enabled": ducking.enabled,
            "duck_level_db": ducking.duck_level_db,
            "ptt_auto_manual_enabled": ducking.ptt_auto_manual_enabled,
            "remote_dj_gain_db": rdj.gain_db,
        }
        changed_fields = []
        changes = {}
        for field in _PIPELINE_AUDIT_FIELDS:
            old = before.get(field) if before is not None else None
            new = after[field]
            if before is not None and old == new:
                continue
            changed_fields.append(field)
            changes[field] = {"old": old, "new": new}
        if changed_fields:
            action = "create" if before is None else "update"
            emit_config_change_event(
                category="hardware",
                title=f"Audio pipeline configuration {action}d",
                action=action,
                object_type="hardware.AudioPipeline",
                object_id=obj.pk,
                object_name=str(obj),
                changed_fields=changed_fields,
                changes=changes,
                redacted_fields=[],
                request=request,
                apply_modes={
                    field: _PIPELINE_APPLY_MODES[field]
                    for field in changed_fields
                },
                restart_required=bool(
                    {"sample_rate", "program_gain_db",
                     "audio_gap_diagnostics_enabled"} & set(changed_fields)
                ),
            )

        if "audio_gap_diagnostics_enabled" in set(form.changed_data):
            if request is not None:
                messages.warning(
                    request,
                    "Audio-gap diagnostic preference saved. Restart both the "
                    "IsadoraAir Engine and encoder services for it to take effect.",
                )

        # Only restart the engine if a field that actually requires it
        # changed -- Ducking is read live per PTT, Remote DJ gain per
        # session start, neither needs a rebuild.
        # (restart_fields was decided, and admitted, at the top of save_model;
        # this is the single restart request for the save.)
        if restart_fields:
            try:
                result = UpdaterClient().restart_operator_service("isadoraair-engine.service")
                if admission is not None:
                    engine_restart_safety.record_restart_outcome(
                        getattr(request, "user", None), admission,
                        entry_point="audio_pipeline", target=restart_target,
                        outcome="submitted",
                        detail={"operation_id": str(result.get("operation_id", ""))[:36],
                                "state": str(result.get("state"))[:32]},
                    )
                if result.get("state") in {"accepted", "running"}:
                    operation_id = str(result.get("operation_id", ""))[:36]
                    if request is not None:
                        messages.warning(
                            request,
                            f"Engine restart is still pending (operation {operation_id}).",
                        )
                    emit_event(
                        category="hardware", level="warning",
                        title="Protected engine restart remains pending",
                        detail={"operation_id": operation_id},
                        dedupe_key="hardware|protected_engine_restart_pending",
                    )
            except BackendError as exc:
                if admission is not None:
                    engine_restart_safety.record_restart_outcome(
                        getattr(request, "user", None), admission,
                        entry_point="audio_pipeline", target=restart_target,
                        outcome="broker_rejected", detail={"error": str(exc)[:200]},
                    )
                if request is not None:
                    messages.error(
                        request,
                        "Audio configuration was saved, but the protected broker could not "
                        f"request the engine restart: {str(exc)[:160]}",
                    )
                emit_event(
                    category="hardware",
                    level="error",
                    title="Protected engine restart request failed after audio pipeline save",
                    detail={"error": str(exc)[:500]},
                    dedupe_key="hardware|protected_engine_restart_failed",
                )


class _DeviceFieldAdmin(admin.ModelAdmin):
    """Swap the 'device' CharField for a Select populated from the
    runtime hardware enumeration. Subclasses set `_enumerate` to the
    aplay-/arecord-backed discovery function."""
    _enumerate = None
    _identity_direction = None

    list_display = ["name", "device", "sort_order"]
    list_editable = ["sort_order"]
    ordering = ["sort_order", "name"]

    def delete_model(self, request, obj):
        fields = _audio_snapshot_fields(self.model)
        before = _current_audio_snapshot(obj, fields)
        super().delete_model(request, obj)
        _audit_audio_device_change(
            request=request,
            action="delete",
            object_type=f"hardware.{self.model.__name__}",
            before=before,
            after=None,
        )

    def delete_queryset(self, request, queryset):
        # Django's default delete-selected action calls delete_queryset(), not
        # delete_model().  Freeze one compact safe snapshot per selected row so
        # bulk deletion cannot bypass the same audit contract.
        fields = _audio_snapshot_fields(self.model)
        snapshots = [_current_audio_snapshot(obj, fields) for obj in queryset]
        super().delete_queryset(request, queryset)
        for before in snapshots:
            _audit_audio_device_change(
                request=request,
                action="delete",
                object_type=f"hardware.{self.model.__name__}",
                before=before,
                after=None,
            )

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if "device" in form.base_fields and callable(self._enumerate):
            choices = list(self._enumerate())
            # preserve current value even if hardware changed since last save
            if obj and obj.device and not any(obj.device == c[0] for c in choices):
                choices = [(obj.device, f"{obj.device} (UNAVAILABLE)")] + choices
            choices = [("", "— not configured —")] + choices
            form.base_fields["device"].widget = forms.Select(choices=choices)
        if "device_identity" in form.base_fields and self._identity_direction:
            # Identity discovery is display-time convenience only. It must
            # never make the admin fail or discard the stable ID recovery is
            # waiting for when hardware happens to be disconnected.
            try:
                identities = list_alsa_card_identities(self._identity_direction)
            except Exception:
                identities = []
            choices = [(identity.card_id, identity.label) for identity in identities]
            current = obj.device_identity if obj else ""
            if current and not any(current == value for value, _label in choices):
                choices = [(current, f"{current} — currently unavailable")] + choices
            choices = [("", "— not configured —")] + choices
            identity_field = form.base_fields["device_identity"]
            identity_field.widget = forms.Select(choices=choices)
            direction_label = (
                "playback" if self._identity_direction == "playback" else "capture"
            )
            identity_field.help_text = (
                f"Lists currently detected {direction_label}-capable ALSA cards. "
                "Only the stable short card ID is stored; hardware and USB-location "
                "details are shown only to help identify the device. A configured "
                "device that is disconnected remains selected as currently unavailable. "
                "Ignored while identity kind is blank."
            )
        return form


@admin.register(AudioOutput)
class AudioOutputAdmin(_DeviceFieldAdmin):
    _enumerate = staticmethod(list_output_devices)
    _identity_direction = "playback"

    def get_fieldsets(self, request, obj=None):
        fieldsets = [
            (None, {"fields": ["name", "device", "sort_order"]}),
            # [P0] 1.3C -- automatic hotplug recovery only activates for
            # this output once a stable identity is set here; blank keeps
            # today's behavior (no automatic rebuild-on-return), but
            # containment (a lost/blocked output can't stall a sibling
            # output) applies regardless -- see
            # library/services/engine.py's OutputRecoverySlot machinery.
            # Shown for every AudioOutput row, same as AudioInput's
            # equivalent section, not just Studio Monitor/Stereotool
            # Input -- mirrors AudioInputAdmin exactly.
            ("Automatic Recovery (device identity)", {
                "fields": ["device_identity_kind", "device_identity"],
                "description": "Optional. The identity dropdown lists currently "
                                "detected playback devices and shows descriptive "
                                "hardware/location details while storing only the "
                                "stable ALSA short card ID. A configured device that "
                                "is disconnected remains selected as unavailable. "
                                "A raw device path like 'plughw:2,0' can "
                                "point at a different physical card after a "
                                "hotplug re-enumeration, so automatic rebuild-on-"
                                "return is disabled unless a stable identity is set "
                                "here. "
                                "Changes here apply live on Save (no engine restart "
                                "needed). For Studio Monitor, changing the identity "
                                "explicitly retargets only that output branch; an "
                                "unchanged identity leaves its healthy sink alone. "
                                "The device field above is a fallback while a stable "
                                "identity is enabled; changing it alone does not move "
                                "the live Studio Monitor sink. With no stable identity, "
                                "a Studio Monitor device change swaps live. For every "
                                "other output (including Stereotool Input), a device "
                                "change still requires a restart.",
            }),
        ]
        if obj and obj.name == STUDIO_MONITOR_NAME:
            fieldsets.append(("AGC (Studio Monitor Leveling)", {
                "fields": ["agc_enabled", "agc_ratio", "agc_threshold", "agc_soft_knee", "agc_makeup_gain_db"],
                "description": "Interim leveling for this output only "
                                "(compressor + makeup gain + safety limiter). "
                                "Not the transmitter feed — StereoTool will "
                                "handle that separately. Changes apply live "
                                "on Save, no engine restart needed.",
            }))
        controls = _mixer_controls_for_role(obj, "output")
        if controls:
            fieldsets.append(("Hardware Mixer Controls (Output)", {
                "fields": _mixer_field_names(controls),
                "description": "Output-side ALSA mixer controls for this "
                                "output's card (Master/Headphone/Speaker/etc). "
                                "The card's input-side controls (Mic, Capture, "
                                "Input Source, …) live on the matching Audio "
                                "Input page. Changes apply immediately to the "
                                "hardware on Save.",
            }))
        return fieldsets

    def get_form(self, request, obj=None, **kwargs):
        # Same synthetic-field guard as AudioInputAdmin: keep our
        # mixer_N field names out of modelform_factory's `fields`
        # validation (it only accepts real model fields).
        fields = kwargs.pop("fields", None)
        if fields is None:
            from django.contrib.admin.utils import flatten_fieldsets
            fields = flatten_fieldsets(self.get_fieldsets(request, obj))
        kwargs["fields"] = [f for f in fields if not f.startswith("mixer_")]
        form = super().get_form(request, obj, **kwargs)
        controls, signature = _mixer_page(obj, "output")
        form._mixer_control_map = _inject_mixer_form_fields(form, controls, signature)
        return form

    def save_model(self, request, obj, form, change):
        fields = _audio_snapshot_fields(AudioOutput)
        before = _persisted_audio_snapshot(AudioOutput, obj, fields) if change else None
        super().save_model(request, obj, form, change)
        # [P0] 1.3C integration-bug fix -- this used to ALSO write a
        # separate "reload_agc_config" command directly to the historical
        # engine_cmd.json single slot here, racing hardware/signals.py's post_save
        # handler (fired a moment earlier, inside super().save_model()
        # above) for the same single-slot IPC file: whichever write
        # landed second silently clobbered the first before the engine
        # ever polled it, so a Studio Monitor save's identity-refresh
        # command ("reload_audio_output") was reliably overwritten by
        # this AGC-only command and never reached the engine. Fixed at
        # the root by folding the AGC reapply INTO "reload_audio_output"
        # itself (see engine.py's _check_commands handler) -- Studio
        # Monitor now has exactly one live-reload command for a save,
        # written exactly once by the signal, covering device identity +
        # device swap + AGC together. Nothing to write here anymore.
        _apply_mixer_form_changes_for_effective_target(
            request, obj, form, "playback"
        )
        _audit_audio_device_change(
            request=request,
            action="update" if change else "create",
            object_type="hardware.AudioOutput",
            before=before,
            after=_current_audio_snapshot(obj, fields),
        )


@admin.register(AudioInput)
class AudioInputAdmin(_DeviceFieldAdmin):
    _enumerate = staticmethod(list_input_devices)
    _identity_direction = "capture"

    def get_fieldsets(self, request, obj=None):
        fieldsets = [
            (None, {"fields": ["name", "device", "sort_order"]}),
            # [P0] 1.3B2 -- automatic hotplug recovery only activates for
            # this input once a stable identity is set here; blank keeps
            # today's behavior (device errors degrade to silence, no
            # automatic rebuild -- see library/services/audio_recovery.py).
            ("Automatic Recovery (device identity)", {
                "fields": ["device_identity_kind", "device_identity"],
                "description": "Optional. The identity dropdown lists currently "
                                "detected capture devices and shows descriptive "
                                "hardware/location details while storing only the "
                                "stable ALSA short card ID. A configured device that "
                                "is disconnected remains selected as unavailable. "
                                "A raw device path like 'plughw:2,0' can "
                                "point at a different physical card after a "
                                "hotplug re-enumeration, so automatic recovery is "
                                "disabled unless a stable identity is set here. "
                                "Saving this form does not change the existing input "
                                "runtime lifecycle; the engine loads input identity "
                                "configuration on startup.",
            }),
            ("Software Gain", {
                "fields": ["gain_db"],
                "description": "Applied in the on-air mix, independent of the "
                                "hardware controls below.",
            }),
        ]
        controls = _mixer_controls_for_role(obj, "input")
        if controls:
            fieldsets.append(("Hardware Mixer Controls (Input)", {
                "fields": _mixer_field_names(controls),
                "description": "Input-side ALSA mixer controls for this "
                                "input's card (Mic/Capture/Input Source/etc). "
                                "The card's output-side controls (Master, "
                                "Headphone, Speaker, IEC958, …) live on the "
                                "matching Audio Output page. Changes apply "
                                "immediately to the hardware on Save.",
            }))
        return fieldsets

    def get_form(self, request, obj=None, **kwargs):
        # _changeform_view calls get_form(fields=flatten_fieldsets(...)).
        # Django's OWN base get_form() ALSO internally derives `fields`
        # from get_fieldsets() whenever it isn't explicitly passed at
        # all (confirmed live -- calling get_form() directly with no
        # `fields` kwarg hit the exact same FieldError as the admin
        # view path). Either way, whatever `fields` ends up being,
        # our own synthetic "mixer_N" names from get_fieldsets() above
        # must never reach modelform_factory (it validates `fields`
        # against real model fields) -- so always compute and filter it
        # explicitly here rather than only when a caller happens to
        # pass one in.
        fields = kwargs.pop("fields", None)
        if fields is None:
            from django.contrib.admin.utils import flatten_fieldsets
            fields = flatten_fieldsets(self.get_fieldsets(request, obj))
        kwargs["fields"] = [f for f in fields if not f.startswith("mixer_")]
        form = super().get_form(request, obj, **kwargs)
        controls, signature = _mixer_page(obj, "input")
        form._mixer_control_map = _inject_mixer_form_fields(form, controls, signature)
        return form

    def save_model(self, request, obj, form, change):
        fields = _audio_snapshot_fields(AudioInput)
        before = _persisted_audio_snapshot(AudioInput, obj, fields) if change else None
        super().save_model(request, obj, form, change)
        _apply_mixer_form_changes_for_effective_target(
            request, obj, form, "capture"
        )
        _audit_audio_device_change(
            request=request,
            action="update" if change else "create",
            object_type="hardware.AudioInput",
            before=before,
            after=_current_audio_snapshot(obj, fields),
        )


# DuckingConfig and RemoteDJAudioInput used to be their own admin pages;
# they're now edited as folded-in sections on AudioPipeline's page (see
# AudioPipelineForm above), so their standalone registrations are gone.
# The models themselves stay separate -- the engine reads them at
# different lifecycles (per-PTT-toggle for ducking, per-session-start
# for remote DJ gain), which is worth keeping distinct at the code
# level even if the admin UI presents them together.
